"""Immutable YAML and TOML frontmatter value type with safe structured parsers."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["ruamel.yaml"]

import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import assert_never, cast

from ruamel.yaml import YAML, YAMLError  # pyright: ignore[reportMissingTypeStubs]

from .._compat import freeze
from ..errors import ConflictError, Reason
from .text import split_lines_keepends

__all__ = [
    "Frontmatter",
    "FrontmatterFormat",
]


class FrontmatterFormat(StrEnum):
    """Bind the virtual filename to the document's delimiter convention."""

    YAML = "yaml"
    TOML = "toml"

    @property
    def name_in_document(self) -> str:
        """Return the virtual child name addressing this frontmatter block."""
        return f"@frontmatter.{self.value}"

    @property
    def delimiter(self) -> str:
        """Return the canonical opening and closing fence line for this format."""
        return "---" if self is FrontmatterFormat.YAML else "+++"


def _freeze_value(value: object, active: set[int] | None = None) -> object:
    """Recursively freeze parsed mappings, lists, and sets while requiring string mapping keys."""
    if not isinstance(value, (Mapping, list, set)):
        return value
    seen: set[int] = set() if active is None else active
    obj_id = id(cast(object, value))
    if obj_id in seen:
        raise ValueError("Frontmatter contains a cyclic anchor reference")
    seen.add(obj_id)
    try:
        if isinstance(value, Mapping):
            mapping = cast(Mapping[object, object], value)
            frozen: dict[str, object] = {}
            for key, item in mapping.items():
                if not isinstance(key, str):
                    raise TypeError(
                        f"Frontmatter mapping keys must be strings, got {type(key).__name__}"
                    )
                frozen[key] = _freeze_value(item, seen)
            return freeze(frozen)
        if isinstance(value, list):
            items = cast(list[object], value)
            return tuple(_freeze_value(item, seen) for item in items)
        items = cast(set[object], value)
        return frozenset(_freeze_value(item, seen) for item in items)
    finally:
        seen.remove(obj_id)


def _require_mapping(raw: object, label: str) -> frozendict[str, object]:
    """Ensure parsed frontmatter produces a top-level mapping and freeze its contents."""
    if raw is None:
        return freeze({})
    if isinstance(raw, Mapping):
        mapping = cast(Mapping[object, object], raw)
        return cast(frozendict[str, object], _freeze_value(mapping))
    raise TypeError(f"{label} frontmatter must decode to a mapping")


def _parse_yaml_frontmatter(interior: str) -> frozendict[str, object]:
    """Decode YAML 1.2 interior text safely via ruamel.yaml into a deeply frozen mapping."""
    loader = YAML(typ="safe", pure=True)
    try:
        loaded: object = loader.load(interior)  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
    except YAMLError as error:
        raise ValueError(f"Invalid YAML frontmatter: {error}") from error
    return _require_mapping(loaded, "YAML")


def _parse_toml_frontmatter(interior: str) -> frozendict[str, object]:
    """Decode TOML interior text via stdlib tomllib into a deeply frozen mapping."""
    try:
        loaded = tomllib.loads(interior)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid TOML frontmatter: {error}") from error
    return _require_mapping(loaded, "TOML")


def _parse_frontmatter(
    fmt: FrontmatterFormat, interior: str
) -> frozendict[str, object]:
    """Dispatch exhaustively on FrontmatterFormat to parse frontmatter interior."""
    if not interior.strip():
        return freeze({})
    match fmt:
        case FrontmatterFormat.YAML:
            return _parse_yaml_frontmatter(interior)
        case FrontmatterFormat.TOML:
            return _parse_toml_frontmatter(interior)
        case _ as unreachable:  # pyright: ignore[reportUnnecessaryComparison]
            assert_never(unreachable)


def _match_yaml_closing(line: str, opening_len: int) -> bool:
    """Check whether a line closes a YAML frontmatter fence (`---` or `...`)."""
    stripped = line.rstrip("\n").rstrip(" \t")
    if stripped == "...":
        return True
    return len(stripped) >= opening_len and not stripped.strip("-")


def _extract_delimited(
    lines: list[str],
    fmt: FrontmatterFormat,
    matches_closing: Callable[[str], bool],
) -> tuple[Frontmatter, int] | None:
    """Scan lines after line 0 for the first matching closing fence and build Frontmatter."""
    for index in range(1, len(lines)):
        if matches_closing(lines[index]):
            end = sum(len(line) for line in lines[: index + 1])
            return (
                Frontmatter(
                    format=fmt,
                    opening=lines[0],
                    interior="".join(lines[1:index]),
                    closing=lines[index],
                ),
                end,
            )
    return None


def _extract_yaml(lines: list[str]) -> tuple[Frontmatter, int] | None:
    """Extract a leading YAML frontmatter block if properly delimited and closed."""
    first = lines[0].rstrip("\n").rstrip(" \t")
    if not first.startswith("---") or first.strip("-") or not lines[0].endswith("\n"):
        return None
    opening_len = len(first)
    return _extract_delimited(
        lines,
        FrontmatterFormat.YAML,
        lambda line: _match_yaml_closing(line, opening_len),
    )


def _extract_toml(lines: list[str]) -> tuple[Frontmatter, int] | None:
    """Extract a leading TOML frontmatter block delimited by `+++`."""
    first = lines[0].rstrip("\n").rstrip(" \t")
    if first != "+++" or not lines[0].endswith("\n"):
        return None
    return _extract_delimited(
        lines,
        FrontmatterFormat.TOML,
        lambda line: line.rstrip("\n").rstrip(" \t") == "+++",
    )


def _normalize_interior(interior: str) -> str:
    """Ensure nonempty frontmatter interior ends with a newline before the closing fence."""
    return interior + "\n" if interior and not interior.endswith("\n") else interior


@dataclass(frozen=True, slots=True, kw_only=True)
class Frontmatter:
    """Immutable YAML or TOML frontmatter owning delimiters, validation, and parsed data."""

    format: FrontmatterFormat
    opening: str
    interior: str
    closing: str

    def __post_init__(self) -> None:
        """Verify delimiters are nonempty, LF-only, and interior ends cleanly before closing."""
        if not self.opening or not self.closing:
            raise ConflictError(Reason.CONSTRAINT, "Malformed frontmatter delimiters")
        if "\r" in self.opening or "\r" in self.interior or "\r" in self.closing:
            raise ConflictError(
                Reason.CONSTRAINT, "Frontmatter must use LF line endings"
            )
        if self.interior and not self.interior.endswith("\n"):
            raise ConflictError(
                Reason.CONSTRAINT, "Nonempty frontmatter interior must end with LF"
            )

    @classmethod
    def create(cls, fmt: FrontmatterFormat, interior: str) -> Frontmatter:
        """Build a new canonical frontmatter block for `fmt`, rejecting premature closure."""
        normalized = _normalize_interior(interior)
        delimiter = fmt.delimiter
        candidate = cls(
            format=fmt,
            opening=f"{delimiter}\n",
            interior=normalized,
            closing=f"{delimiter}\n",
        )
        candidate._verify_boundary()
        return candidate

    @classmethod
    def parse(cls, text: str) -> Frontmatter:
        """Parse a complete standalone frontmatter block with no trailing body text."""
        extracted, remainder = cls.extract(text)
        if extracted is None or remainder:
            raise ConflictError(Reason.CONSTRAINT, "Invalid frontmatter block")
        return extracted

    @classmethod
    def extract(cls, source: str) -> tuple[Frontmatter | None, str]:
        """Split optional leading YAML or TOML frontmatter from Markdown body text."""
        lines = split_lines_keepends(source)
        if not lines:
            return None, source
        extracted = (
            _extract_yaml(lines)
            if lines[0].startswith("---")
            else _extract_toml(lines)
            if lines[0].startswith("+++")
            else None
        )
        if extracted is None:
            return None, source
        block, end = extracted
        return block, source[end:]

    def _verify_boundary(self) -> None:
        """Reparse rendered frontmatter to reject interiors that prematurely close the fence."""
        rendered = self.render()
        reparsed, remainder = Frontmatter.extract(rendered)
        if reparsed is None or remainder or reparsed != self:
            raise ConflictError(
                Reason.CONSTRAINT, "Frontmatter edit closes or alters delimiter block"
            )

    def with_interior(self, interior: str) -> Frontmatter:
        """Return a new Frontmatter preserving delimiters while validating closure boundaries."""
        candidate = Frontmatter(
            format=self.format,
            opening=self.opening,
            interior=_normalize_interior(interior),
            closing=self.closing,
        )
        candidate._verify_boundary()
        return candidate

    def render(self) -> str:
        """Reconstruct the verbatim frontmatter block including both delimiter lines."""
        return self.opening + self.interior + self.closing

    def data(self) -> frozendict[str, object] | None:
        """Parse and return a deeply immutable mapping, or None if invalid or not a string-keyed mapping."""
        try:
            return _parse_frontmatter(self.format, self.interior)
        except TypeError, ValueError:
            return None
