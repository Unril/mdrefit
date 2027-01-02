"""Install mdrefit's record support before purejq binds functions at compile time."""

from collections.abc import Iterator
from typing import Protocol, cast

import purejq
from purejq import builtins, ops
from purejq.errors import JqError

from ..domain.links import LinkOrigin, format_markdown_link, parse_link_origin
from ..domain.paths import VfsPathPart
from ..source import SourceString
from .records import LazyRecord

__all__ = ["purejq"]

_LINK_KINDS = frozenset({"section", "document", "file"})


class _JqEnv(Protocol):
    def lookup_var(self, name: str) -> object: ...


class _JqArg(Protocol):
    def vals(self, value: object) -> Iterator[object]: ...


def _record_description(value: object, _env: object) -> Iterator[object]:
    """Only original mdrefit records have declared types. Projections are plain jq objects."""
    if isinstance(value, LazyRecord):
        yield value.describe()


def _section_caption(value: object, _env: object) -> Iterator[object]:
    """Section names already contain the normalized title and actual heading markers."""
    if isinstance(value, dict):
        row = cast(dict[str, object], value)
        name, occurrence = row.get("name"), row.get("occurrence")
        if isinstance(name, str) and (
            occurrence is None or isinstance(occurrence, int)
        ):
            yield str(VfsPathPart(name, occurrence))


def _tree_line(value: object, _env: object) -> Iterator[object]:
    if isinstance(value, str):
        yield SourceString(value, "tree")


def _markdown(value: object, _env: object) -> Iterator[object]:
    if isinstance(value, str):
        yield SourceString(value, "md")


def _jq_alt(row: dict[str, object], primary: str, fallback: str) -> object:
    """Match jq's `//` alternative operator without triggering fallback on empty strings."""
    first = row.get(primary)
    return row.get(fallback) if first is None or first is False else first


def _coerce_origin(raw: object) -> LinkOrigin:
    if raw is None:
        return None
    if isinstance(raw, str):
        return parse_link_origin(raw)
    if isinstance(raw, list):
        return tuple(cast(list[str], raw))
    raise ValueError("md_link_from expects a workspace-relative path or '/'")


def _link_field_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise JqError(f"Expected string {name} for md_link, got {type(value).__name__}")
    return value


def _format_link_row(
    value: object,
    raw_origin: object,
    *,
    source_root: str | None,
    relative_root: str | None,
) -> str | None:
    """Validate one origin/record pair and return the formatted link, or None if skipped."""
    try:
        origin = _coerce_origin(raw_origin)
    except ValueError as err:
        raise JqError(str(err)) from err
    if not isinstance(value, dict):
        raise JqError(f"Cannot index {type(value).__name__} with string 'kind'")
    row = cast(dict[str, object], value)
    kind = row.get("kind")
    if not isinstance(kind, str) or kind not in _LINK_KINDS:
        return None
    label = _link_field_str(_jq_alt(row, "title", "name"), "label")
    target = (
        None
        if kind == "section" and origin is None
        else _link_field_str(_jq_alt(row, "document", "path"), "path")
    )
    raw_slug = row.get("slug")
    slug = (
        None
        if raw_slug is None or raw_slug is False
        else _link_field_str(raw_slug, "slug")
    )
    try:
        return format_markdown_link(
            kind=kind,
            label=label,
            target=target,
            slug=slug,
            origin=origin,
            source_root=source_root,
            relative_root=relative_root,
        )
    except ValueError as err:
        raise JqError(str(err)) from err


def _md_link(value: object, env: object, origin_arg: object) -> Iterator[object]:
    """Format a Markdown link via the domain formatter while keeping lazy fields deferred."""
    context = cast(dict[str, object], cast(_JqEnv, env).lookup_var("__mdrefit"))
    source_root = cast(str | None, context.get("source"))
    relative_root = cast(str | None, context.get("relative"))
    for raw_origin in cast(_JqArg, origin_arg).vals(value):
        formatted = _format_link_row(
            value,
            raw_origin,
            source_root=source_root,
            relative_root=relative_root,
        )
        if formatted is not None:
            yield formatted


# Remove when the minimum purejq version ranks subclasses like their base types.
_ranks = cast(dict[type[object], int], ops._RANKS)  # pyright: ignore[reportPrivateUsage]
_ranks[LazyRecord] = _ranks[dict]
_ranks[SourceString] = _ranks[str]
builtins.PY_BUILTINS["_mdrefit_record_description", 0] = _record_description
builtins.PY_BUILTINS["_mdrefit_tree_line", 0] = _tree_line
builtins.PY_BUILTINS["_mdrefit_section_caption", 0] = _section_caption
builtins.PY_BUILTINS["_mdrefit_markdown", 0] = _markdown
builtins.PY_BUILTINS["_mdrefit_md_link", 1] = _md_link
