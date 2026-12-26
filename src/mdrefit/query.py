"""Read-only lazy VFS and link query layer backed by purejq."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["purejq", "purejq.errors"]

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from difflib import get_close_matches
from enum import StrEnum
from itertools import islice
from typing import Any, NamedTuple, cast

import purejq
from purejq.errors import JqError, JqParseError

from .domain.documents import Document, Section
from .domain.frontmatter import Frontmatter
from .domain.link_checks import (
    LinkStatus,
    ResolvedLinkTarget,
    anchor_slug,
    resolve_local_path,
)
from .domain.links import Link, LinkKind
from .domain.markdown import LineNumber
from .domain.paths import (
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
    VirtualWorkspace,
    validate_glob,
)
from .errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
)

__all__ = [
    "QueryMeta",
    "QueryResult",
    "QueryTemplate",
    "ResolvedLink",
    "VfsNode",
    "VfsQuery",
    "query_nodes",
    "query_vfs",
    "walk_vfs",
]


_ROOT_PATH = VfsPath()
_CONTENT_FIELDS = frozenset({"body", "content"})
_LINK_FIELDS = frozenset({"links"})
_FRONTMATTER_FIELDS = frozenset({"frontmatter"})
_LINE_SPAN_FIELDS = frozenset({"line", "end_line", "body_start", "body_end"})
_ALL_LAZY_FIELDS = (
    _CONTENT_FIELDS | _LINK_FIELDS | _FRONTMATTER_FIELDS | _LINE_SPAN_FIELDS
)
_INTROSPECTION_BUILTINS = frozenset(
    {"keys", "keys_unsorted", "to_entries", "with_entries", "map_values"}
)
_SUGGESTION_LIMIT = 5


class QueryTemplate(StrEnum):
    """Built-in read-only query presets carrying defaults and metadata flags."""

    BROKEN_LINKS = "broken_links"
    LINKS = "links"
    BACKLINKS = "backlinks"
    FRONTMATTER = "frontmatter"


_TEMPLATE_EXPRESSIONS: dict[QueryTemplate, str] = {
    QueryTemplate.BROKEN_LINKS: (
        '.links[] | select(.status == "broken_file" or .status == "broken_fragment")'
    ),
    QueryTemplate.LINKS: ".links[]",
    QueryTemplate.FRONTMATTER: "select(.frontmatter != null) | {path, frontmatter}",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Standalone read-only VFS query (zero subclass override widening)."""

    root: VfsPath = _ROOT_PATH
    max_depth: int | None = None
    heading_depth: int | None = None
    select: str | None = None
    vars: Mapping[str, object] | None = None
    no_ignore: bool = False
    exclude: tuple[str, ...] = ()
    slurp: bool = False
    template: QueryTemplate | None = None
    include_meta: bool = False
    skip: int = 0
    limit: int | None = None

    def validate(self) -> tuple[str, ...]:
        """Validate query bounds and exclusion globs, returning normalized excludes."""
        _validate_non_negative("max_depth", self.max_depth)
        _validate_non_negative("heading_depth", self.heading_depth)
        _validate_non_negative("skip", self.skip)
        if self.limit is not None and self.limit < 1:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"limit must be >= 1, got {self.limit}"
            )
        normalized = tuple(
            valid
            for pattern in self.exclude
            if (valid := validate_glob(pattern)) is not None
        )
        return normalized


def _validate_non_negative(name: str, value: int | None) -> None:
    """Reject negative depth or skip arguments with InputError."""
    if value is not None and value < 0:
        raise InputError(
            InputErrorCode.INVALID_QUERY, f"{name} must be non-negative, got {value}"
        )


def _json_value(value: object) -> object:
    """Convert domain immutable types and YAML/TOML dates into JSON-ready values."""
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): _json_value(item) for key, item in mapping.items()}
    if isinstance(value, (tuple, list, frozenset, set)):
        seq = cast(tuple[object, ...] | list[object] | frozenset[object], value)
        return [_json_value(item) for item in seq]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, VfsPath):
        return str(value)
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLink:
    """Link enriched with owning VfsPath and cached VFS resolution for queries."""

    source: VfsPath
    document: VfsPath
    target: str
    resolved: VfsPath | None
    fragment: str | None
    kind: LinkKind
    status: LinkStatus
    line: LineNumber

    def to_record(self) -> dict[str, object]:
        """Serialize this link into a fixed 8-key dict preserving explicit nulls."""
        return {
            "source": str(self.source),
            "document": str(self.document),
            "target": self.target,
            "resolved": str(self.resolved) if self.resolved is not None else None,
            "fragment": self.fragment,
            "kind": self.kind.value,
            "status": self.status.value,
            "line": int(self.line),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsNode:
    """Flat immutable record emitted lazily for each visited VFS entry."""

    path: VfsPath
    kind: VfsEntryKind
    name: str
    parent: VfsPath | None
    fs_depth: int
    heading_depth: int
    stem: str | None = None
    suffix: str | None = None
    size: int | None = None
    slug: str | None = None
    title: str | None = None
    document: VfsPath | None = None
    level: int | None = None
    occurrence: int | None = None
    line: LineNumber | None = None
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None
    frontmatter: frozendict[str, object] | None = None
    content: str | None = None
    body: str | None = None
    links: tuple[ResolvedLink, ...] | None = None

    def to_summary(self) -> dict[str, object]:
        """Emit compact 2-4 key default summary matching the query return format."""
        if self.kind is VfsEntryKind.DIRECTORY:
            return {"path": str(self.path), "kind": self.kind.value}
        if self.kind is VfsEntryKind.FILE or self.line is None:
            return {
                "path": str(self.path),
                "kind": self.kind.value,
                "size": self.size,
            }
        end_line = _opt_int(self.end_line)
        return {
            "path": str(self.path),
            "kind": self.kind.value,
            "line": int(self.line),
            "end_line": end_line if end_line is not None else int(self.line),
        }

    def to_record(self) -> dict[str, object]:
        """Serialize non-null fields of this node into a JSON-ready dict for jq."""
        frontmatter = (
            cast(dict[str, object], _json_value(self.frontmatter))
            if self.frontmatter is not None
            else None
        )
        links = (
            [link.to_record() for link in self.links]
            if self.links is not None
            else None
        )
        raw: dict[str, object] = {
            "path": str(self.path),
            "kind": self.kind.value,
            "name": self.name,
            "parent": _opt_str(self.parent),
            "fs_depth": self.fs_depth,
            "heading_depth": self.heading_depth,
            "stem": self.stem,
            "suffix": self.suffix,
            "size": self.size,
            "slug": self.slug,
            "title": self.title,
            "document": _opt_str(self.document),
            "level": self.level,
            "occurrence": self.occurrence,
            "line": _opt_int(self.line),
            "end_line": _opt_int(self.end_line),
            "body_start": _opt_int(self.body_start),
            "body_end": _opt_int(self.body_end),
            "frontmatter": frontmatter,
            "content": self.content,
            "body": self.body,
            "links": links,
        }
        return {key: value for key, value in raw.items() if value is not None}


def _opt_str(value: VfsPath | None) -> str | None:
    return None if value is None else str(value)


def _opt_int(value: LineNumber | None) -> int | None:
    return None if value is None else int(value)


class _DocNodeFields(NamedTuple):
    line: LineNumber | None = None
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None
    frontmatter: frozendict[str, object] | None = None
    content: str | None = None
    body: str | None = None


def _doc_node_fields(
    doc: Document | None,
    frontmatter_only: Frontmatter | None,
    *,
    include_content: bool,
) -> _DocNodeFields:
    """Extract optional document line, frontmatter, and body fields for a VfsNode."""
    if doc is None:
        fm = frontmatter_only.data() if frontmatter_only is not None else None
        return _DocNodeFields(frontmatter=fm)
    full_text = doc.render()
    total = _line_count(full_text)
    body_start, body_end = _document_body_span(doc)
    return _DocNodeFields(
        line=LineNumber(1),
        end_line=LineNumber(total if total > 0 else 1),
        body_start=body_start,
        body_end=body_end,
        frontmatter=doc.frontmatter.data() if doc.frontmatter is not None else None,
        content=full_text if include_content else None,
        body=doc.body.source if include_content else None,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryMeta:
    """Opt-in execution completeness diagnostics for read-only queries."""

    scanned: int
    excluded: tuple[VfsPath, ...]
    skipped: tuple[str, ...]
    total: int


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryResult[T]:
    """Paginated read-only query result carrying optional execution metadata."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None


@dataclass(frozen=True, slots=True)
class _LoadFlags:
    """Lazy per-document loading switches derived from template or jq AST."""

    content: bool = False
    links: bool = False
    frontmatter: bool = False
    line_spans: bool = False

    @property
    def any_enabled(self) -> bool:
        """Return True when any document-content feature must inspect file bytes."""
        return self.content or self.links or self.frontmatter or self.line_spans

    @property
    def needs_parse(self) -> bool:
        """Return True when full Markdown heading parsing is required beyond frontmatter."""
        return self.content or self.line_spans


@dataclass(slots=True)
class _ScanTracker:
    """Collect deduplicated completeness diagnostics during one query pass."""

    workspace: VirtualWorkspace
    fail_on_read_error: bool
    scanned: int = 0
    excluded: list[VfsPath] = field(default_factory=list)
    _excluded_seen: set[VfsPath] = field(default_factory=set)
    skipped: dict[VfsPath, str] = field(default_factory=dict)
    _slug_cache: dict[VfsPath, frozenset[str] | None] = field(default_factory=dict)
    _entry_cache: dict[VfsPath, VfsEntry | None] = field(default_factory=dict)

    def on_skipped(self, path: VfsPath, reason: str) -> None:
        """Record a skipped path once without aborting traversal."""
        self.skipped.setdefault(path, f"{path}: {reason}")

    def on_excluded(self, path: VfsPath) -> None:
        """Record a top-most excluded path once."""
        if path not in self._excluded_seen:
            self._excluded_seen.add(path)
            self.excluded.append(path)

    def read_document_text(self, path: VfsPath) -> str | None:
        """Read document text, recording skips when meta mode is active or failing closed."""
        try:
            text = self.workspace.read_text(path)
        except (ConflictError, StorageError) as err:
            if self.fail_on_read_error:
                raise
            self.on_skipped(path, str(err))
            return None
        return text

    def _resolve_cached(self, path: VfsPath) -> VfsEntry | None:
        """Resolve and cache a referenced link target with always-on skip tracking."""
        if not all(part.is_physical for part in path.parts):
            return None
        if path in self._entry_cache:
            return self._entry_cache[path]
        try:
            entry = self.workspace.resolve(path, on_skipped=self.on_skipped)
        except StorageError as err:
            if err.code not in (
                StorageErrorCode.PATH_RESERVED,
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            ):
                raise
            entry = None
        self._entry_cache[path] = entry
        return entry

    def _cached_slugs(self, path: VfsPath) -> frozenset[str] | None:
        """Read and cache heading slugs for a target document, recording unreadable targets."""
        if path in self._slug_cache:
            return self._slug_cache[path]
        try:
            doc = Document.parse(self.workspace.read_text(path))
            slugs: frozenset[str] | None = frozenset(doc.parsed_markdown().slugs)
        except (ConflictError, StorageError) as err:
            slugs = None
            self.on_skipped(path, str(err))
        self._slug_cache[path] = slugs
        return slugs

    def resolve_link_target(self, link: Link, document: VfsPath) -> ResolvedLinkTarget:
        """Resolve a syntactic Link against the VFS into status, path, and decoded fragment."""
        frag = anchor_slug(link.fragment) or None
        local = resolve_local_path(link, document)
        if local is None or local[1] is None:
            return ResolvedLinkTarget(
                status=LinkStatus.EXTERNAL, resolved=None, fragment=frag
            )
        target_path = local[1]
        entry = self._resolve_cached(target_path)
        if entry is None:
            status = (
                LinkStatus.SKIPPED
                if target_path in self.skipped
                else LinkStatus.BROKEN_FILE
            )
            return ResolvedLinkTarget(
                status=status,
                resolved=None if status is LinkStatus.BROKEN_FILE else target_path,
                fragment=frag,
            )
        if not frag:
            return ResolvedLinkTarget(
                status=LinkStatus.OK, resolved=target_path, fragment=None
            )
        if entry.kind is not VfsEntryKind.DOCUMENT:
            return ResolvedLinkTarget(
                status=LinkStatus.BROKEN_FRAGMENT, resolved=target_path, fragment=frag
            )
        slugs = self._cached_slugs(target_path)
        if slugs is None:
            return ResolvedLinkTarget(
                status=LinkStatus.SKIPPED, resolved=target_path, fragment=frag
            )
        return ResolvedLinkTarget(
            status=LinkStatus.OK if frag in slugs else LinkStatus.BROKEN_FRAGMENT,
            resolved=target_path,
            fragment=frag,
        )

    def resolve_document_links(
        self,
        doc_path: VfsPath,
        doc: Document,
        fm_lines: int,
        *,
        line_range: tuple[int, int] | None = None,
    ) -> tuple[ResolvedLink, ...]:
        """Resolve syntactic links in doc (optionally bounded to line_range) past frontmatter."""
        if doc_path not in self._slug_cache:
            self._slug_cache[doc_path] = frozenset(doc.parsed_markdown().slugs)
        resolved: list[ResolvedLink] = []
        for link in doc.links():
            adj_line = fm_lines + int(link.line) - 1
            if line_range is not None and not (
                line_range[0] <= adj_line <= line_range[1]
            ):
                continue
            target = self.resolve_link_target(link, doc_path)
            resolved.append(
                ResolvedLink(
                    source=doc_path,
                    document=doc_path,
                    target=link.target,
                    resolved=target.resolved,
                    fragment=target.fragment,
                    kind=link.kind,
                    status=target.status,
                    line=LineNumber(adj_line),
                )
            )
        return tuple(resolved)

    def to_meta(self, total: int) -> QueryMeta:
        """Freeze collected scan diagnostics into a QueryMeta snapshot."""
        return QueryMeta(
            scanned=self.scanned,
            excluded=tuple(self.excluded),
            skipped=tuple(self.skipped.values()),
            total=total,
        )


def _line_count(text: str) -> int:
    """Count display lines in LF-normalized text."""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _matches_kinds(node: VfsNode, kinds: frozenset[VfsEntryKind] | None) -> bool:
    """Report whether node satisfies an optional kind filter."""
    return kinds is None or node.kind in kinds


def _const_str(node: object) -> str | None:
    """Extract a string value from a purejq `('const', str)` tuple."""
    if not isinstance(node, tuple):
        return None
    pair = cast(tuple[object, ...], node)
    if len(pair) == 2 and pair[0] == "const" and isinstance(pair[1], str):
        return pair[1]
    return None


def _getpath_head_const(node: object) -> str | None:
    """Return the first constant path segment of a purejq getpath([...]) call."""
    if not isinstance(node, tuple):
        return None
    cur_tuple = cast(tuple[object, ...], node)
    if len(cur_tuple) < 2 or cur_tuple[0] != "collect":
        return None
    cur: object = cur_tuple[1]
    while isinstance(cur, tuple):
        items = cast(tuple[object, ...], cur)
        if len(items) < 2 or items[0] != "comma":
            return _const_str(items)
        cur = items[1]
    return _const_str(cur)


def _call_field_name(target: object, arg: object) -> str | None:
    """Extract top-level field name from `has(...)` or `getpath([...])` calls."""
    if not isinstance(arg, list):
        return None
    args = cast(list[object], arg)
    if len(args) != 1:
        return None
    if target == "has":
        return _const_str(args[0])
    if target == "getpath":
        return _getpath_head_const(args[0])
    return None


def _is_select_call(node: object) -> bool:
    """Return True if node is a purejq `select(...)` call AST tuple."""
    if not isinstance(node, tuple):
        return False
    items = cast(tuple[object, ...], node)
    return len(items) == 3 and items[0] == "call" and items[1] == "select"


def _is_node_target(target: object, bound_vars: frozenset[str], *, slurp: bool) -> bool:
    """Return True if target refers to a VfsNode root, bound alias, select(), or slurp element."""
    if target == ("identity",):
        return True
    if not isinstance(target, tuple):
        return False
    items = cast(tuple[object, ...], target)
    if (
        len(items) == 2
        and items[0] == "var"
        and isinstance(items[1], str)
        and items[1] in bound_vars
    ):
        return True
    if _is_select_call(items):
        return True
    if len(items) == 3 and items[0] == "pipe" and _is_select_call(items[2]):
        return _is_node_target(items[1], bound_vars, slurp=slurp)
    return (
        slurp
        and len(items) >= 2
        and items[0] in ("iterate", "index")
        and _is_node_target(items[1], bound_vars, slurp=False)
    )


def _collect_pobject_keys(entries: object, found: set[str]) -> None:
    """Extract constant keys from purejq `('pobject', [(key_node, pat, default), ...])` entries."""
    if not isinstance(entries, list):
        return
    for entry in cast(list[object], entries):
        if isinstance(entry, tuple):
            parts = cast(tuple[object, ...], entry)
            if parts and (key := _const_str(parts[0])) is not None:
                found.add(key)


def _extract_as_patterns(
    patterns: object, found: set[str], *, from_node: bool
) -> frozenset[str]:
    """Extract bound variable names and (for node targets) destructured object keys."""
    if not isinstance(patterns, list):
        return frozenset()
    names: set[str] = set()
    for pat in cast(list[object], patterns):
        if not isinstance(pat, tuple):
            continue
        pair = cast(tuple[object, ...], pat)
        if len(pair) == 2 and pair[0] == "pvar" and isinstance(pair[1], str):
            names.add(pair[1])
        elif from_node and len(pair) == 2 and pair[0] == "pobject":
            _collect_pobject_keys(pair[1], found)
    return frozenset(names)


def _direct_field_name(
    items: tuple[object, ...], bound_vars: frozenset[str], *, slurp: bool
) -> str | None:
    """Return the top-level VfsNode field accessed by a purejq AST node, if any."""
    if len(items) < 3:
        return None
    kind, target, arg = items[0], items[1], items[2]
    if _is_node_target(target, bound_vars, slurp=slurp):
        if kind == "field" and isinstance(arg, str):
            return arg
        if kind == "index":
            return _const_str(arg)
    if kind == "call":
        return _call_field_name(target, arg)
    return None


def _is_introspection_call(items: tuple[object, ...]) -> bool:
    """Return True when a purejq AST node calls a whole-object introspection builtin."""
    return (
        len(items) >= 2
        and items[0] == "call"
        and isinstance(items[1], str)
        and items[1] in _INTROSPECTION_BUILTINS
    )


def _collect_as_node(
    items: tuple[object, ...],
    found: set[str],
    bound_vars: frozenset[str],
    *,
    slurp: bool,
) -> None:
    """Propagate node-alias bindings and destructured keys across a purejq `as` expression."""
    _collect_ast_fields(items[1], found, bound_vars, slurp=slurp)
    extra: frozenset[str] = (
        _extract_as_patterns(items[2], found, from_node=True)
        if _is_node_target(items[1], bound_vars, slurp=slurp)
        else frozenset()
    )
    _collect_ast_fields(items[3], found, bound_vars | extra, slurp=slurp)


def _collect_tuple_fields(
    items: tuple[object, ...],
    found: set[str],
    bound_vars: frozenset[str],
    *,
    slurp: bool,
) -> None:
    """Collect direct top-level field names referenced inside one tuple AST node."""
    if len(items) == 4 and items[0] == "as":
        _collect_as_node(items, found, bound_vars, slurp=slurp)
        return
    if _is_introspection_call(items):
        found.update(_ALL_LAZY_FIELDS)
    field = _direct_field_name(items, bound_vars, slurp=slurp)
    if field is not None:
        found.add(field)
    for child in items:
        _collect_ast_fields(child, found, bound_vars, slurp=slurp)


def _collect_ast_fields(
    node: object,
    found: set[str],
    bound_vars: frozenset[str] = frozenset(),
    *,
    slurp: bool = False,
) -> None:
    """Collect direct top-level node field names referenced in a purejq AST."""
    if isinstance(node, tuple):
        _collect_tuple_fields(
            cast(tuple[object, ...], node), found, bound_vars, slurp=slurp
        )
    elif isinstance(node, list):
        for child in cast(list[object], node):
            _collect_ast_fields(child, found, bound_vars, slurp=slurp)


def _compile_select(expression: str, *, slurp: bool = False) -> tuple[Any, _LoadFlags]:
    """Parse and compile a jq filter once, returning the program and auto-load flags."""
    jq_mod: Any = purejq
    try:
        ast_node: object = jq_mod.parse(expression)
        program: Any = jq_mod.compile(expression)
    except (JqParseError, JqError) as err:
        raise InputError(
            InputErrorCode.INVALID_QUERY, f"Invalid jq query {expression!r}: {err}"
        ) from err
    fields: set[str] = set()
    _collect_ast_fields(ast_node, fields, slurp=slurp)
    return program, _LoadFlags(
        content=bool(fields & _CONTENT_FIELDS),
        links=bool(fields & _LINK_FIELDS),
        frontmatter=bool(fields & _FRONTMATTER_FIELDS),
        line_spans=bool(fields & _LINE_SPAN_FIELDS),
    )


def _split_physical_and_virtual(
    workspace: VirtualWorkspace,
    path: VfsPath,
    on_skipped: Callable[[VfsPath, str], None],
) -> tuple[VfsPath, tuple[VfsPathPart, ...], bool]:
    """Split a VfsPath into `(physical, virtual_tail, was_skipped)`."""
    for index, part in enumerate(path.parts):
        prefix = VfsPath(path.parts[: index + 1])
        if part.is_virtual:
            if part.occurrence is not None:
                return VfsPath(path.parts[:index]), path.parts[index:], False
            skipped_here = False

            def _mark_skipped(skipped_path: VfsPath, reason: str) -> None:
                nonlocal skipped_here
                skipped_here = True
                on_skipped(skipped_path, reason)

            entry = workspace.resolve(prefix, on_skipped=_mark_skipped)
            if skipped_here:
                return prefix, (), True
            if entry is None:
                return VfsPath(path.parts[:index]), path.parts[index:], False
    return path, (), False


def _fm_line_count(fm: Frontmatter | None) -> int:
    """Count newline-terminated lines in a rendered frontmatter block, or 0 if absent."""
    return fm.render().count("\n") if fm is not None else 0


def _document_body_span(doc: Document) -> tuple[LineNumber | None, LineNumber | None]:
    """Return 1-based inclusive preamble line span for doc, or (None, None) when empty."""
    if not doc.body.source:
        return None, None
    fm_lines = _fm_line_count(doc.frontmatter)
    return LineNumber(fm_lines + 1), LineNumber(fm_lines + _line_count(doc.body.source))


def _make_fs_node(
    entry: VfsEntry,
    fs_depth: int,
    *,
    doc: Document | None = None,
    frontmatter_only: Frontmatter | None = None,
    include_content: bool = False,
    links: tuple[ResolvedLink, ...] | None = None,
) -> VfsNode:
    """Build a VfsNode for a DIRECTORY, FILE, or DOCUMENT entry."""
    parent = entry.path.parent if entry.path.parts else None
    is_file = entry.kind in {VfsEntryKind.DOCUMENT, VfsEntryKind.FILE}
    document_path = entry.path if entry.kind is VfsEntryKind.DOCUMENT else None
    fields = _doc_node_fields(doc, frontmatter_only, include_content=include_content)
    return VfsNode(
        path=entry.path,
        kind=entry.kind,
        name=entry.path.name,
        parent=parent,
        fs_depth=fs_depth,
        heading_depth=0,
        stem=entry.path.stem if is_file else None,
        suffix=entry.path.suffix if is_file else None,
        size=entry.size if is_file else None,
        document=document_path,
        line=fields.line,
        end_line=fields.end_line,
        body_start=fields.body_start,
        body_end=fields.body_end,
        frontmatter=fields.frontmatter,
        content=fields.content,
        body=fields.body,
        links=links,
    )


def _section_links(
    doc_links: tuple[ResolvedLink, ...] | None,
    source_path: VfsPath,
    line: LineNumber,
    end_line: LineNumber,
) -> tuple[ResolvedLink, ...] | None:
    """Slice document-level resolved links down to those falling inside a section range."""
    if doc_links is None:
        return None
    return tuple(
        replace(link, source=source_path)
        for link in doc_links
        if int(line) <= int(link.line) <= int(end_line)
    )


def _section_body_span(
    body_start_idx: int, body_end_idx: int, fm_lines: int
) -> tuple[LineNumber | None, LineNumber | None]:
    """Convert zero-based heading body bounds into 1-based inclusive line numbers."""
    if body_start_idx < body_end_idx:
        return (
            LineNumber(fm_lines + body_start_idx),
            LineNumber(fm_lines + body_end_idx - 1),
        )
    return None, None


def _iter_section_nodes(
    doc_path: VfsPath,
    doc: Document,
    fs_depth: int,
    fm_lines: int,
    *,
    heading_depth: int | None,
    include_content: bool,
    doc_links: tuple[ResolvedLink, ...] | None,
) -> Iterator[VfsNode]:
    """Yield parsed section nodes in preorder within heading_depth."""
    parsed = doc.parsed_markdown()
    preorder_index = 0
    stack: list[tuple[Section, VfsPath, VfsPath, int, int | None]] = [
        (section, doc_path.child(part), doc_path, 1, part.occurrence)
        for part, section in reversed(list(doc.children.addressed()))
    ]
    while stack:
        section, path, parent, depth, occ = stack.pop()
        heading = parsed.headings[preorder_index]
        slug = parsed.slugs[preorder_index]
        line = LineNumber(fm_lines + int(heading.start))
        end_line = LineNumber(int(line) + max(1, _line_count(section.render())) - 1)
        body_start, body_end = _section_body_span(
            int(heading.body_start), int(heading.body_end), fm_lines
        )
        preorder_index += 1
        if heading_depth is None or depth <= heading_depth:
            yield VfsNode(
                path=path,
                kind=VfsEntryKind.SECTION,
                name=path.parts[-1].name,
                parent=parent,
                fs_depth=fs_depth,
                heading_depth=depth,
                slug=slug,
                title=section.heading.title,
                document=doc_path,
                level=section.heading.level,
                occurrence=occ,
                line=line,
                end_line=end_line,
                body_start=body_start,
                body_end=body_end,
                content=section.render() if include_content else None,
                body=section.body.source if include_content else None,
                links=_section_links(doc_links, path, line, end_line),
            )
        stack.extend(
            (child, path.child(part), path, depth + 1, part.occurrence)
            for part, child in reversed(list(section.children.addressed()))
        )


def _iter_document_virtual_nodes(
    doc_path: VfsPath,
    doc: Document,
    fs_depth: int,
    *,
    heading_depth: int | None,
    include_content: bool,
    doc_links: tuple[ResolvedLink, ...] | None,
) -> Iterator[VfsNode]:
    """Yield frontmatter and section nodes for doc within heading_depth."""
    if heading_depth == 0:
        return
    fm = doc.frontmatter
    fm_lines = _fm_line_count(fm)
    if fm is not None:
        fm_part = VfsPathPart(fm.format.name_in_document)
        fm_end = LineNumber(max(1, _line_count(fm.render())))
        fm_body_start = LineNumber(2) if fm.interior else None
        fm_body_end = LineNumber(max(2, int(fm_end) - 1)) if fm.interior else None
        yield VfsNode(
            path=doc_path.child(fm_part),
            kind=VfsEntryKind.FRONTMATTER,
            name=fm_part.name,
            parent=doc_path,
            fs_depth=fs_depth,
            heading_depth=1,
            document=doc_path,
            line=LineNumber(1),
            end_line=fm_end,
            body_start=fm_body_start,
            body_end=fm_body_end,
            frontmatter=fm.data(),
            content=fm.interior if include_content else None,
            body=fm.interior if include_content else None,
        )
    if doc.children:
        yield from _iter_section_nodes(
            doc_path,
            doc,
            fs_depth,
            fm_lines,
            heading_depth=heading_depth,
            include_content=include_content,
            doc_links=doc_links,
        )


def _load_shallow_document(
    entry: VfsEntry, fs_depth: int, raw_text: str, flags: _LoadFlags
) -> tuple[VfsNode, Document | None, tuple[ResolvedLink, ...] | None] | None:
    """Apply lossless link pre-filter and frontmatter-only extraction at heading_depth=0."""
    if flags.links and "](" not in raw_text and "]:" not in raw_text:
        fm_only = Frontmatter.extract(raw_text)[0] if flags.frontmatter else None
        return (
            _make_fs_node(entry, fs_depth, frontmatter_only=fm_only, links=()),
            None,
            (),
        )
    if not flags.links and flags.frontmatter:
        fm_only = Frontmatter.extract(raw_text)[0]
        return _make_fs_node(entry, fs_depth, frontmatter_only=fm_only), None, None
    return None


def _load_document_entry(
    entry: VfsEntry,
    fs_depth: int,
    query: VfsQuery,
    flags: _LoadFlags,
    tracker: _ScanTracker,
) -> tuple[VfsNode | None, Document | None, tuple[ResolvedLink, ...] | None]:
    """Load just enough of a document entry for the requested heading depth and load flags."""
    needs_virtual = query.heading_depth != 0
    if not needs_virtual and not flags.any_enabled:
        return _make_fs_node(entry, fs_depth), None, None
    raw_text = tracker.read_document_text(entry.path)
    if raw_text is None:
        return None, None, None
    tracker.scanned += 1
    if not needs_virtual and not flags.needs_parse:
        shallow = _load_shallow_document(entry, fs_depth, raw_text, flags)
        if shallow is not None:
            return shallow
    doc = Document.parse(raw_text)
    fm_lines = _fm_line_count(doc.frontmatter)
    doc_links = (
        tracker.resolve_document_links(entry.path, doc, fm_lines)
        if flags.links
        else None
    )
    node = _make_fs_node(
        entry,
        fs_depth,
        doc=doc,
        include_content=flags.content,
        links=doc_links,
    )
    return node, doc, doc_links


def _emit_document_tree(
    entry: VfsEntry,
    fs_depth: int,
    query: VfsQuery,
    kinds: frozenset[VfsEntryKind] | None,
    flags: _LoadFlags,
    tracker: _ScanTracker,
) -> Iterator[VfsNode]:
    """Emit a document node and its virtual descendants respecting lazy load flags."""
    doc_node, doc, doc_links = _load_document_entry(
        entry, fs_depth, query, flags, tracker
    )
    if doc_node is None:
        return
    if _matches_kinds(doc_node, kinds):
        yield doc_node
    if doc is not None:
        for child in _iter_document_virtual_nodes(
            entry.path,
            doc,
            fs_depth,
            heading_depth=query.heading_depth,
            include_content=flags.content,
            doc_links=doc_links,
        ):
            if _matches_kinds(child, kinds):
                yield child


def _walk_directory(
    directory: VfsPath,
    depth: int,
    query: VfsQuery,
    excludes: tuple[str, ...],
    kinds: frozenset[VfsEntryKind] | None,
    flags: _LoadFlags,
    tracker: _ScanTracker,
    *,
    report_excluded: bool,
) -> Iterator[VfsNode]:
    """Walk directory entries recursively within max_depth using ignore/exclude filtering."""
    if query.max_depth is not None and depth > query.max_depth:
        return
    children = tracker.workspace.list_children(
        directory,
        include_ignored=query.no_ignore,
        exclude_globs=excludes,
        on_skipped=tracker.on_skipped,
        on_excluded=tracker.on_excluded if report_excluded else None,
    )
    for child in children:
        if child.kind is VfsEntryKind.DOCUMENT:
            yield from _emit_document_tree(child, depth, query, kinds, flags, tracker)
            continue
        node = _make_fs_node(child, depth)
        if _matches_kinds(node, kinds):
            yield node
        if child.kind is VfsEntryKind.DIRECTORY:
            yield from _walk_directory(
                child.path,
                depth + 1,
                query,
                excludes,
                kinds,
                flags,
                tracker,
                report_excluded=report_excluded,
            )


def _missing_virtual_root_error(
    target: VfsPath, all_nodes: list[VfsNode]
) -> ConflictError:
    """Build ConflictError(MISSING) listing up to 5 close candidate virtual paths."""
    candidates = [str(node.path) for node in all_nodes]
    close = get_close_matches(str(target), candidates, n=_SUGGESTION_LIMIT, cutoff=0.4)
    if not close and target.parts:
        leaf_map: defaultdict[str, list[str]] = defaultdict(list)
        for node in all_nodes:
            leaf_map[node.name].append(str(node.path))
        leaf_matches = get_close_matches(
            target.parts[-1].name, list(leaf_map), n=_SUGGESTION_LIMIT, cutoff=0.4
        )
        for name in leaf_matches:
            close.extend(leaf_map[name])
        close = close[:_SUGGESTION_LIMIT]
    detail = f"Path not found: {target}"
    if close:
        detail = f"{detail}. Did you mean: {', '.join(close)}?"
    return ConflictError(Reason.MISSING, detail)


def _iter_rebased_virtual_nodes(
    all_nodes: list[VfsNode],
    target: VfsPath,
    heading_depth: int | None,
    kinds: frozenset[VfsEntryKind] | None,
) -> Iterator[VfsNode]:
    """Rebase matching virtual subtree nodes relative to target and filter by depth/kind."""
    root_node = next((node for node in all_nodes if node.path == target), None)
    if root_node is None:
        raise _missing_virtual_root_error(target, all_nodes)
    base_depth = root_node.heading_depth
    for node in all_nodes:
        rel_depth = node.heading_depth - base_depth
        if node.path != target and not node.path.has_prefix(target):
            continue
        if heading_depth is not None and rel_depth > heading_depth:
            continue
        rebased = replace(node, fs_depth=0, heading_depth=rel_depth)
        if _matches_kinds(rebased, kinds):
            yield rebased


class _RootSkipFlag:
    """Track whether resolving an explicit query root triggered tracker.on_skipped."""

    def __init__(self, tracker: _ScanTracker) -> None:
        self._tracker = tracker
        self.skipped = False

    def __call__(self, path: VfsPath, reason: str) -> None:
        self.skipped = True
        self._tracker.on_skipped(path, reason)


def _attach_virtual_root_links(
    doc_path: VfsPath,
    doc: Document,
    fm_lines: int,
    target_node: VfsNode,
    rebased: list[VfsNode],
    tracker: _ScanTracker,
) -> Iterator[VfsNode]:
    """Resolve links inside a virtual root's line span and attach them to rebased sections."""
    doc_links: tuple[ResolvedLink, ...]
    if target_node.line is not None and target_node.end_line is not None:
        doc_links = tracker.resolve_document_links(
            doc_path,
            doc,
            fm_lines,
            line_range=(int(target_node.line), int(target_node.end_line)),
        )
    else:
        doc_links = ()
    for node in rebased:
        if (
            node.kind is VfsEntryKind.SECTION
            and node.line is not None
            and node.end_line is not None
        ):
            yield replace(
                node,
                links=_section_links(doc_links, node.path, node.line, node.end_line),
            )
        else:
            yield node


def _walk_virtual_root(
    doc_path: VfsPath,
    tail: tuple[VfsPathPart, ...],
    query: VfsQuery,
    kinds: frozenset[VfsEntryKind] | None,
    flags: _LoadFlags,
    tracker: _ScanTracker,
) -> Iterator[VfsNode]:
    """Walk a query rooted at a frontmatter or heading node inside one document."""
    skip_flag = _RootSkipFlag(tracker)
    entry = tracker.workspace.resolve(doc_path, on_skipped=skip_flag)
    if skip_flag.skipped:
        return
    if entry is None or entry.kind is not VfsEntryKind.DOCUMENT:
        raise ConflictError(Reason.MISSING, f"Path not found: {query.root}")
    raw_text = tracker.read_document_text(doc_path)
    if raw_text is None:
        return
    tracker.scanned += 1
    doc = Document.parse(raw_text)
    fm_lines = _fm_line_count(doc.frontmatter)
    all_nodes = list(
        _iter_document_virtual_nodes(
            doc_path,
            doc,
            0,
            heading_depth=None,
            include_content=flags.content,
            doc_links=None,
        )
    )
    target = VfsPath(doc_path.parts + tail)
    rebased = list(
        _iter_rebased_virtual_nodes(all_nodes, target, query.heading_depth, kinds)
    )
    if not flags.links or not rebased:
        yield from rebased
        return
    target_node = next(n for n in all_nodes if n.path == target)
    yield from _attach_virtual_root_links(
        doc_path, doc, fm_lines, target_node, rebased, tracker
    )


def _walk_with_tracker(
    query: VfsQuery,
    excludes: tuple[str, ...],
    kinds: frozenset[VfsEntryKind] | None,
    flags: _LoadFlags,
    tracker: _ScanTracker,
    *,
    report_excluded: bool,
) -> Iterator[VfsNode]:
    """Internal traversal sharing one _ScanTracker for caching and diagnostics."""
    if not query.root.parts:
        yield from _walk_directory(
            VfsPath(),
            1,
            query,
            excludes,
            kinds,
            flags,
            tracker,
            report_excluded=report_excluded,
        )
        return
    skip_flag = _RootSkipFlag(tracker)
    physical, tail, split_skipped = _split_physical_and_virtual(
        tracker.workspace, query.root, skip_flag
    )
    if split_skipped:
        return
    if tail:
        yield from _walk_virtual_root(physical, tail, query, kinds, flags, tracker)
        return
    entry = tracker.workspace.resolve(physical, on_skipped=skip_flag)
    if skip_flag.skipped:
        return
    if entry is None:
        raise ConflictError(Reason.MISSING, f"Path not found: {query.root}")
    if entry.kind is VfsEntryKind.DOCUMENT:
        yield from _emit_document_tree(entry, 0, query, kinds, flags, tracker)
        return
    root_node = _make_fs_node(entry, 0)
    if _matches_kinds(root_node, kinds):
        yield root_node
    if entry.kind is VfsEntryKind.DIRECTORY:
        yield from _walk_directory(
            entry.path,
            1,
            query,
            excludes,
            kinds,
            flags,
            tracker,
            report_excluded=report_excluded,
        )


def walk_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    kinds: frozenset[VfsEntryKind] | None = None,
    content: bool = False,
    links: bool = False,
    frontmatter: bool = False,
    line_spans: bool = False,
) -> Iterator[VfsNode]:
    """Lazily traverse workspace entries and parsed Markdown structure under query bounds."""
    excludes = query.validate()
    flags = _LoadFlags(
        content=content,
        links=links,
        frontmatter=frontmatter,
        line_spans=line_spans,
    )
    tracker = _ScanTracker(
        workspace=workspace, fail_on_read_error=not query.include_meta
    )
    yield from _walk_with_tracker(
        query, excludes, kinds, flags, tracker, report_excluded=query.include_meta
    )


def _run_jq(
    program: Any | None,
    records: Iterator[object],
    *,
    vars_map: Mapping[str, object] | None,
    slurp: bool,
) -> Iterator[object]:
    """Evaluate a compiled jq filter over records in streaming or slurp mode."""
    jq_vars = dict(vars_map) if vars_map else None
    if program is None:
        if slurp:
            yield list(records)
        else:
            yield from records
        return
    try:
        if slurp:
            yield from cast(Iterator[object], program.run(list(records), vars=jq_vars))
        else:
            for record in records:
                yield from cast(Iterator[object], program.run(record, vars=jq_vars))
    except JqError as err:
        raise InputError(
            InputErrorCode.INVALID_QUERY, f"jq evaluation failed: {err}"
        ) from err


def _paginate[T](
    items: Iterator[T], skip: int, limit: int | None, *, include_meta: bool
) -> tuple[tuple[T, ...], bool, int | None, int]:
    """Slice outputs with early-stop when meta is off, or full counting when meta is on."""
    if include_meta:
        materialized = list(items)
        total = len(materialized)
        end = skip + limit if limit is not None else total
        page = tuple(materialized[skip:end])
        truncated = skip + len(page) < total
        next_skip = skip + len(page) if truncated else None
        return page, truncated, next_skip, total
    if limit is None:
        page = tuple(islice(items, skip, None))
        return page, False, None, len(page)
    probe = list(islice(items, skip, skip + limit + 1))
    truncated = len(probe) > limit
    page = tuple(probe[:limit])
    next_skip = skip + len(page) if truncated else None
    return page, truncated, next_skip, len(page)


def _resolve_root_node(query: VfsQuery, tracker: _ScanTracker) -> VfsNode | None:
    """Resolve query.root to its single VfsNode without inflating tracker.scanned."""
    probe = replace(query, max_depth=0, heading_depth=0)
    probe_tracker = _ScanTracker(
        workspace=tracker.workspace,
        fail_on_read_error=tracker.fail_on_read_error,
    )
    nodes = list(
        _walk_with_tracker(
            probe,
            (),
            None,
            _LoadFlags(),
            probe_tracker,
            report_excluded=False,
        )
    )
    tracker.skipped.update(probe_tracker.skipped)
    return nodes[0] if nodes else None


def _backlinks_plan(
    query: VfsQuery, tracker: _ScanTracker
) -> tuple[VfsQuery, frozenset[VfsEntryKind], str | None, dict[str, object]]:
    """Build traversal query, jq expression, and private jq vars for template='backlinks'."""
    if not query.root.parts:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "template 'backlinks' requires a non-empty root",
        )
    if query.max_depth is not None:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "template 'backlinks' does not support max_depth",
        )
    target = _resolve_root_node(query, tracker)
    if target is None or target.kind is VfsEntryKind.FRONTMATTER:
        return query, frozenset(), None, {}
    scan_query = replace(query, root=VfsPath(), heading_depth=0)
    if target.kind is VfsEntryKind.DIRECTORY:
        expr = (
            ".links[] | select(.resolved != null and "
            '(.resolved == $__mdrefit_target or (.resolved | startswith($__mdrefit_target + "/"))))'
        )
        return (
            scan_query,
            frozenset({VfsEntryKind.DOCUMENT}),
            expr,
            {"__mdrefit_target": str(target.path)},
        )
    if target.kind is VfsEntryKind.SECTION:
        expr = ".links[] | select(.resolved == $__mdrefit_doc and .fragment == $__mdrefit_slug)"
        return (
            scan_query,
            frozenset({VfsEntryKind.DOCUMENT}),
            expr,
            {
                "__mdrefit_doc": str(target.document),
                "__mdrefit_slug": target.slug,
            },
        )
    expr = ".links[] | select(.resolved == $__mdrefit_target)"
    return (
        scan_query,
        frozenset({VfsEntryKind.DOCUMENT}),
        expr,
        {"__mdrefit_target": str(target.path)},
    )


def _link_template_kinds(
    query: VfsQuery, tracker: _ScanTracker
) -> frozenset[VfsEntryKind] | None:
    """Select target kinds for broken_links/links, returning None for empty roots."""
    if not query.root.parts:
        return frozenset({VfsEntryKind.DOCUMENT})
    target = _resolve_root_node(query, tracker)
    if target is None or target.kind in {VfsEntryKind.FILE, VfsEntryKind.FRONTMATTER}:
        return None
    if target.kind is VfsEntryKind.SECTION:
        return frozenset({VfsEntryKind.SECTION})
    return frozenset({VfsEntryKind.DOCUMENT})


def _template_plan(
    template: QueryTemplate, query: VfsQuery, tracker: _ScanTracker
) -> tuple[
    VfsQuery, frozenset[VfsEntryKind], _LoadFlags, str | None, dict[str, object]
]:
    """Resolve traversal scope, lazy flags, and base jq expression for a QueryTemplate."""
    if query.heading_depth is not None:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"template {template.value!r} does not support explicit heading_depth",
        )
    if template is QueryTemplate.BACKLINKS:
        scan_query, kinds, expr, tvars = _backlinks_plan(query, tracker)
        return scan_query, kinds, _LoadFlags(links=True), expr, tvars
    if template is QueryTemplate.FRONTMATTER:
        if query.root.parts:
            target = _resolve_root_node(query, tracker)
            if target is None or target.kind not in {
                VfsEntryKind.DIRECTORY,
                VfsEntryKind.DOCUMENT,
            }:
                return query, frozenset(), _LoadFlags(), None, {}
        return (
            replace(query, heading_depth=0),
            frozenset({VfsEntryKind.DOCUMENT}),
            _LoadFlags(frontmatter=True),
            _TEMPLATE_EXPRESSIONS[template],
            {},
        )
    kinds = _link_template_kinds(query, tracker)
    if kinds is None:
        return query, frozenset(), _LoadFlags(), None, {}
    return (
        replace(query, heading_depth=0),
        kinds,
        _LoadFlags(links=True),
        _TEMPLATE_EXPRESSIONS[template],
        {},
    )


def _run_template_stream(
    workspace_query: VfsQuery,
    excludes: tuple[str, ...],
    kinds: frozenset[VfsEntryKind],
    flags: _LoadFlags,
    template_expr: str | None,
    template_vars: dict[str, object],
    user_program: Any | None,
    user_vars: Mapping[str, object] | None,
    *,
    slurp: bool,
    include_meta: bool,
    tracker: _ScanTracker,
) -> Iterator[object]:
    """Run a template jq pipeline per node, then apply optional slurp and user select."""
    if template_expr is None:
        base_items: Iterator[object] = iter(())
    else:
        template_program, _ = _compile_select(template_expr)
        node_records = (
            cast(object, node.to_record())
            for node in _walk_with_tracker(
                workspace_query,
                excludes,
                kinds,
                flags,
                tracker,
                report_excluded=include_meta,
            )
        )
        base_items = _run_jq(
            template_program, node_records, vars_map=template_vars, slurp=False
        )
    return _run_jq(user_program, base_items, vars_map=user_vars, slurp=slurp)


def query_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    force_content: bool = False,
) -> QueryResult[object]:
    """Filter VFS nodes through purejq with templates, AST auto-loading, slurp, and opt-in meta."""
    excludes = query.validate()
    include_meta = query.include_meta or query.template is QueryTemplate.BROKEN_LINKS
    tracker = _ScanTracker(workspace=workspace, fail_on_read_error=not include_meta)
    user_program: Any | None = None
    user_flags = _LoadFlags()
    if query.select is not None:
        user_program, user_flags = _compile_select(query.select, slurp=query.slurp)
    if force_content:
        user_flags = replace(user_flags, content=True)
    if query.template is not None:
        scan_query, kinds, flags, template_expr, tvars = _template_plan(
            query.template, query, tracker
        )
        if force_content:
            flags = replace(flags, content=True)
        outputs = _run_template_stream(
            scan_query,
            excludes,
            kinds,
            flags,
            template_expr,
            tvars,
            user_program,
            query.vars,
            slurp=query.slurp,
            include_meta=include_meta,
            tracker=tracker,
        )
    elif user_program is None:
        summaries = (
            cast(object, node.to_summary())
            for node in _walk_with_tracker(
                query,
                excludes,
                None,
                _LoadFlags(content=force_content),
                tracker,
                report_excluded=include_meta,
            )
        )
        outputs = _run_jq(None, summaries, vars_map=None, slurp=query.slurp)
    else:
        records = (
            cast(object, node.to_record())
            for node in _walk_with_tracker(
                query,
                excludes,
                None,
                user_flags,
                tracker,
                report_excluded=include_meta,
            )
        )
        outputs = _run_jq(user_program, records, vars_map=query.vars, slurp=query.slurp)
    items, truncated, next_skip, total = _paginate(
        outputs, query.skip, query.limit, include_meta=include_meta
    )
    return QueryResult(
        items=items,
        truncated=truncated,
        next_skip=next_skip,
        meta=tracker.to_meta(total) if include_meta else None,
    )


def query_nodes(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    content: bool = False,
) -> QueryResult[VfsNode]:
    """Return typed VfsNode results directly for CLI tree/raw output without dict round-trips."""
    if query.select is not None or query.template is not None:
        raise ValueError("query_nodes does not accept select or template")
    excludes = query.validate()
    include_meta = query.include_meta
    tracker = _ScanTracker(workspace=workspace, fail_on_read_error=not include_meta)
    nodes = _walk_with_tracker(
        query,
        excludes,
        None,
        _LoadFlags(content=content),
        tracker,
        report_excluded=include_meta,
    )
    items, truncated, next_skip, total = _paginate(
        nodes, query.skip, query.limit, include_meta=include_meta
    )
    return QueryResult(
        items=items,
        truncated=truncated,
        next_skip=next_skip,
        meta=tracker.to_meta(total) if include_meta else None,
    )
