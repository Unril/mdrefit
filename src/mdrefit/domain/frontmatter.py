"""Immutable YAML and TOML frontmatter value type with safe structured parsers."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = [
    "ruamel.yaml",
    "ruamel.yaml.nodes",
    "ruamel.yaml.tokens",
    "tomlkit",
    "tomlkit.items",
    "tomlkit.exceptions",
]

import re
import tomllib
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import dataclass, replace
from enum import StrEnum
from io import StringIO
from math import isnan
from typing import cast

import tomlkit
from more_itertools import collapse
from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode
from ruamel.yaml.tokens import ValueToken
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AbstractTable, AoT, Array, Item, Table, Whitespace

from .._compat import freeze
from ..errors import ConflictError, Reason
from .edits import CharOffset, Edit, compose
from .text import line_count

__all__ = [
    "Frontmatter",
    "FrontmatterFormat",
    "FrontmatterMerge",
]

_MISSING = sentinel("_MISSING")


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

    def closes(self, fence: str, opening_len: int) -> bool:
        """TOML requires exactly three pluses. YAML also accepts dots or a longer fence."""
        if self is FrontmatterFormat.TOML:
            return fence == self.delimiter
        return fence == "..." or (len(fence) >= opening_len and not fence.strip("-"))


def _freeze_mapping(
    mapping: Mapping[object, object], active: set[int]
) -> frozendict[str, object]:
    """Freeze a mapping while requiring string keys."""
    frozen: dict[str, object] = {}
    for key, item in mapping.items():
        if not isinstance(key, str):
            raise TypeError(
                f"Frontmatter mapping keys must be strings, got {type(key).__name__}"
            )
        frozen[key] = _freeze_value(item, active)
    return freeze(frozen)


def _freeze_value(value: object, active: set[int] | None = None) -> object:
    """Recursively freeze parsed mappings, lists, and sets while requiring string mapping keys."""
    if not isinstance(value, (Mapping, list, tuple, set)):
        return value
    seen: set[int] = set() if active is None else active
    obj_id = id(cast(object, value))
    if obj_id in seen:
        raise ValueError("Frontmatter contains a cyclic anchor reference")
    seen.add(obj_id)
    try:
        if isinstance(value, Mapping):
            return _freeze_mapping(cast(Mapping[object, object], value), seen)
        if isinstance(value, (list, tuple)):
            items = cast(list[object] | tuple[object, ...], value)
            return tuple(_freeze_value(item, seen) for item in items)
        items = cast(set[object], value)
        return frozenset(_freeze_value(item, seen) for item in items)
    finally:
        seen.remove(obj_id)


def _typed_value(value: object) -> object:
    """Compare frozen metadata without Python equating True, 1 and 1.0."""
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value)
        return {key: _typed_value(item) for key, item in items.items()}
    if isinstance(value, tuple):
        return tuple(_typed_value(item) for item in cast(tuple[object, ...], value))
    if isinstance(value, frozenset):
        return frozenset(_typed_value(item) for item in cast(frozenset[object], value))
    if isinstance(value, float) and isnan(value):
        return float, "nan"
    return type(value), value


@dataclass(frozen=True, slots=True, kw_only=True)
class FrontmatterMerge:
    """The block and the donor keys needed for undo and overwrite warnings."""

    block: Frontmatter
    keys: tuple[str, ...]
    overwritten: tuple[str, ...]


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
        """Split already decoded Markdown without consuming any further U+FEFF."""
        block = cls.leading(source)
        if block is None:
            return None, source
        return block, source[block.end :]

    @property
    def end(self) -> int:
        """Return the first character offset after the closing fence."""
        return len(self.opening) + len(self.interior) + len(self.closing)

    @property
    def line_count(self) -> int:
        """Count all lines up to and including the closing fence."""
        return line_count(self.render())

    @classmethod
    def leading(cls, source: str) -> Frontmatter | None:
        """Read the leading block without decoding metadata or copying the body."""
        if not source.startswith(("---", "+++")):
            return None
        start = source.find("\n") + 1
        if not start:
            return None
        opening = source[:start].rstrip("\n \t")
        if opening == "+++":
            fmt = FrontmatterFormat.TOML
        elif not opening.strip("-"):
            fmt = FrontmatterFormat.YAML
        else:
            return None
        pos = start
        while pos < len(source):
            newline = source.find("\n", pos)
            end = len(source) if newline == -1 else newline + 1
            line = source[pos:end]
            if fmt.closes(line.rstrip("\n \t"), len(opening)):
                return cls(
                    format=fmt,
                    opening=source[:start],
                    interior=source[start:pos],
                    closing=line,
                )
            pos = end
        return None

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
        candidate = replace(self, interior=_normalize_interior(interior))
        candidate._verify_boundary()
        return candidate

    def _parse_edit(
        self,
    ) -> tuple[frozendict[str, object], _EditSource]:
        """Keep editable source local to one operation, alongside its frozen values."""
        try:
            if self.format == FrontmatterFormat.TOML:
                document = tomlkit.parse(self.interior)
                return _mapping(document.unwrap()), _TomlSource(document)
            return _parse_yaml(self.interior)
        except (TypeError, ValueError, YAMLError, TOMLKitError) as exc:
            raise ConflictError(
                Reason.CONSTRAINT, f"Expected a valid {self.format} frontmatter mapping"
            ) from exc

    def merge_into(self, receiver: Frontmatter | None) -> FrontmatterMerge:
        """Shallow-merge once and report overwritten keys in donor order."""
        donor, source = self._parse_edit()
        keys = tuple(donor)
        if receiver is None:
            return FrontmatterMerge(block=self, keys=keys, overwritten=())
        if self.format != receiver.format:
            raise ConflictError(Reason.CONSTRAINT, "Frontmatter formats must match")
        current, target = receiver._parse_edit()
        block = receiver.with_interior(target.replace_keys(source, keys))
        _verify_values(block.data(), {**current, **donor})
        return FrontmatterMerge(
            block=block,
            keys=keys,
            overwritten=tuple(key for key in keys if key in current),
        )

    def restore_keys(
        self,
        *,
        reviewed: Frontmatter,
        original: Frontmatter | None,
        keys: tuple[str, ...],
    ) -> Frontmatter:
        """Restore owned keys only if their reviewed values and types still match."""
        current, target = self._parse_edit()
        expected, before = reviewed._parse_edit()
        prior, source = (
            original._parse_edit() if original else (dict[str, object](), None)
        )
        live = dict(current)
        for key in keys:
            if _typed_value(live.get(key, _MISSING)) != _typed_value(
                expected.get(key, _MISSING)
            ):
                raise ConflictError(Reason.MODIFIED, f"Frontmatter key changed: {key}")
            if key in prior:
                live[key] = prior[key]
            else:
                live.pop(key, None)
        annotations = target.annotations(keys)
        added = annotations and annotations - before.annotations(keys)
        result = self.with_interior(target.replace_keys(source, keys))
        _verify_values(result.data(), live)
        if not added:
            return result
        _, rendered = result._parse_edit()
        if discarded := added & (annotations - rendered.annotations(keys)):
            key, _ = next(iter(discarded))
            raise ConflictError(
                Reason.MODIFIED,
                f"Restoring {key or ', '.join(keys)} would discard a comment or array formatting",
            )
        return result

    def render(self) -> str:
        """Reconstruct the verbatim frontmatter block including both delimiter lines."""
        return self.opening + self.interior + self.closing

    def data(self) -> frozendict[str, object] | None:
        """Read a frozen mapping. Invalid metadata remains available as source text."""
        try:
            if self.format == FrontmatterFormat.TOML:
                return _mapping(tomllib.loads(self.interior))
            return _read_yaml(self.interior)[0]
        except TypeError, ValueError, YAMLError:
            return None


def _mapping(raw: object) -> frozendict[str, object]:
    if not isinstance(raw, Mapping):
        raise TypeError("Expected a mapping")
    mapping = cast(Mapping[object, object], raw)
    return _freeze_mapping(mapping, {id(mapping)})


def _verify_values(actual: object, expected: Mapping[str, object]) -> None:
    if _typed_value(actual) != _typed_value(expected):
        raise ConflictError(
            Reason.CONSTRAINT, "Cannot preserve merged frontmatter values"
        )


# Lazy aliases keep dataclass annotation inspection from importing parsers at startup.
type _YamlRoot = MappingNode | None
type _TomlDocument = tomlkit.TOMLDocument
type _EditSource = _YamlSource | _TomlSource


@dataclass(frozen=True, slots=True)
class _YamlSource:
    text: str
    root: _YamlRoot

    def annotations(self, keys: tuple[str, ...]) -> Counter[tuple[str | None, str]]:
        owned = set(keys)
        return Counter(
            pair for pair in self.comments() if pair[0] is None or pair[0] in owned
        )

    def comments(self) -> Iterator[tuple[str | None, str]]:
        """Associate inline comments with their top-level keys, excluding flow suffixes."""
        if "#" not in self.text:
            return
        root = self.root
        pairs = root.value if root else []
        starts = [_start(key) for key, _ in pairs]
        for offset, text in _yaml_comment_tokens(self.text):
            owner = None
            if offset is not None and root and offset < _end(root):
                index = bisect_right(starts, offset) - 1
                if index >= 0:
                    owner = str(pairs[index][0].value)
            yield owner, text

    def entries(self) -> dict[str, _YamlEntry] | None:
        """Locate mapping entries without including the next key's leading comments."""
        source, root = self.text, self.root
        if root is None:
            return {}
        assert root.start_mark is not None
        if not root.flow_style and root.start_mark.column:
            return None
        value_colons = [
            token.start_mark.index
            for token in YAML(typ="safe", pure=True).scan(source)
            if isinstance(token, ValueToken)
        ]
        entries: dict[str, _YamlEntry] = {}
        prev_end = 0
        for key, value in root.value:
            assert key.start_mark is not None
            start = key.start_mark.index
            if not root.flow_style:
                # Include the explicit "? " key indicator.
                start -= key.start_mark.column
            if key.tag == "tag:yaml.org,2002:merge":
                return None
            if start < prev_end:
                return None
            colon_index = bisect_left(value_colons, _end(key))
            if (
                colon_index >= len(value_colons)
                or value_colons[colon_index] > _start(value)
                or _has_external_alias(key, start)
                or _has_external_alias(value, start)
            ):
                return None
            colon = value_colons[colon_index]
            entries[str(key.value)] = _yaml_entry(source, start, colon, value)
            prev_end = _end(value)
        return entries

    def replace_keys(self, source: _EditSource | None, keys: tuple[str, ...]) -> str:
        """Splice only incoming values into block mappings, leaving untouched source verbatim."""
        assert source is None or isinstance(source, _YamlSource)
        if source is None:
            source = _YamlSource("", None)
        base = self.text
        incoming = source.text
        if self.root and self.root.flow_style:
            return self._replace_flow(incoming, keys)
        receiver = self.entries()
        if source.root and source.root.flow_style:
            # A JSON-style flow pair can omit the space required after a block key.
            incoming = _roundtrip_yaml("", incoming, keys)
            donor = _YamlSource(incoming, _yaml_root(incoming)).entries()
        else:
            donor = source.entries()
        if receiver is None or donor is None:
            return _roundtrip_yaml(base, incoming, keys)
        edits: list[Edit] = []
        additions: list[str] = []
        for key in keys:
            old = receiver.get(key)
            new = donor.get(key)
            if old is not None:
                edits.append(old.replacement(base, new, incoming))
            elif new is not None:
                end = incoming.index("\n", new.end)
                additions.append(incoming[new.start : end + 1])
        return compose(edits, base) + "".join(additions)

    def _replace_flow(self, incoming: str, keys: tuple[str, ...]) -> str:
        """Let YAML handle flow punctuation, retaining untouched pairs and surrounding comments."""
        base, root = self.text, self.root
        assert root is not None
        start, end = _start(root), _end(root)
        updated = _roundtrip_yaml(base[start:end], incoming, keys).removesuffix("\n")
        original = self.entries()
        rendered = _YamlSource(updated, _yaml_root(updated)).entries()
        if original is not None and rendered is not None:
            edits = [
                Edit(
                    start=CharOffset(entry.start),
                    end=CharOffset(entry.end),
                    text=base[old.start : old.end],
                )
                for key, entry in rendered.items()
                if key not in keys
                and (old := original.get(key)) is not None
                and old.end > old.colon + 1
            ]
            updated = compose(edits, updated)
        return base[:start] + updated + base[end:]


def _parse_yaml(text: str) -> tuple[frozendict[str, object], _YamlSource]:
    """Validate values before walking source spans, since aliases can form cycles."""
    values, root = _read_yaml(text)
    # Construction can expand << at any depth, changing source ranges even in nested tables.
    if "<<" in text:
        root = _yaml_root(text)
    return values, _YamlSource(text, root)


def _read_yaml(text: str) -> tuple[frozendict[str, object], _YamlRoot]:
    parser = YAML(typ="safe", pure=True)
    root = _yaml_root(text, parser)
    raw: object = {} if root is None else parser.constructor.construct_document(root)
    return _mapping(raw), root


@dataclass(frozen=True, slots=True)
class _TomlSource:
    document: _TomlDocument

    def annotations(self, keys: tuple[str, ...]) -> Counter[tuple[str | None, str]]:
        """Track comments and array spelling within the keys being restored."""
        owned = set(keys)
        return Counter(
            (key.key, text)
            for key, item in self.document.body
            if key is not None and key.key in owned
            for text in _toml_annotations(item)
        )

    def replace_keys(self, source: _EditSource | None, keys: tuple[str, ...]) -> str:
        """Edit the operation-local document and preserve existing table indentation."""
        assert source is None or isinstance(source, _TomlSource)
        target = self.document
        # tomlkit inserts a blank line before a table when a new scalar precedes it.
        indents = {
            key: table.trivia.indent
            for key in target
            if isinstance(table := target.item(key), Table)
        }
        for key in keys:
            if source is not None and key in source.document:
                target[key] = source.document.item(key)
            elif key in target:
                del target[key]
        for key, indent in indents.items():
            if key in target and isinstance(item := target.item(key), Table):
                item.trivia.indent = indent
        return target.as_string()


def _yaml_comment_tokens(text: str) -> Iterator[tuple[int | None, str]]:
    """Standalone comments have no key and can survive the removal of a neighbor."""
    tokens = YAML(typ="rt").scan(text)
    parts = (
        (token, part)
        for token in tokens
        for part in collapse(token.comment or ())
        if part is not None
    )
    for token, part in parts:
        if isinstance(part, str):  # Block scalar header.
            yield token.start_mark.index, part.strip()
            continue
        mark = part.start_mark
        first, *following = part.value.split("\n")
        if first.strip():
            yield mark.index if mark.column else None, first.strip()
        yield from ((None, line.strip()) for line in following if line.strip())


def _toml_annotations(item: Item) -> Iterator[str]:
    if isinstance(item, Whitespace):
        return
    if item.trivia.comment:
        yield item.trivia.comment.rstrip()
    if isinstance(item, Array):
        yield item.as_string()
    elif isinstance(item, AoT):
        for table in item.body:
            yield table.trivia.comment + table.as_string()
    elif isinstance(item, AbstractTable):
        for _, child in item.value.body:
            yield from _toml_annotations(child)


@dataclass(frozen=True, slots=True, kw_only=True)
class _YamlEntry:
    """Source range of a key and value, excluding its final line separator."""

    start: int
    colon: int
    end: int
    block: bool

    def value_parts(self, source: str) -> tuple[str, str, str]:
        """Split at the comment site, on the header for a block value."""
        value = source[self.colon + 1 : self.end]
        suffix = source[self.end : source.index("\n", self.end)]
        if not self.block or suffix.strip():
            return value, suffix, ""
        header, newline, body = value.partition("\n")
        prefix = re.split(r"[ \t]#", header, maxsplit=1)[0].rstrip()
        return prefix, header[len(prefix) :], newline + body

    def replacement(self, base: str, new: _YamlEntry | None, incoming: str) -> Edit:
        """Replace the value in place or remove the entire entry during undo."""
        end = base.index("\n", self.end)
        if new is None:
            return Edit(start=CharOffset(self.start), end=CharOffset(end + 1), text="")
        old_head, comment, _ = self.value_parts(base)
        head, donor_comment, body = new.value_parts(incoming)
        if comment and head.startswith(comment + "\n"):
            # Restoring a two-line value already puts the key comment back.
            comment = ""
        # A scalar on the next line can have both a key comment and a value comment.
        if self.block and "\n" in old_head:
            header, _, scalar = old_head.partition("\n")
            if "#" in header and not head.startswith(header + "\n"):
                indent = scalar[: len(scalar) - len(scalar.lstrip())]
                head = header + "\n" + indent + head.lstrip()
        return Edit(
            start=CharOffset(self.colon + 1),
            end=CharOffset(end),
            text=head + (comment or donor_comment) + body,
        )


def _start(node: Node) -> int:
    """Composed nodes always have source marks, unlike synthesized nodes."""
    assert node.start_mark is not None
    return node.start_mark.index


def _end(node: Node) -> int:
    assert node.end_mark is not None
    return node.end_mark.index


def _has_external_alias(root: Node, entry_start: int) -> bool:
    """Report whether any node reachable from root aliases an anchor defined before entry_start."""
    stack = [root]
    visited: set[int] = set()
    while stack:
        node = stack.pop()
        node_id = id(node)
        if node_id in visited:
            continue
        visited.add(node_id)
        if _start(node) < entry_start:
            return True
        if isinstance(node, MappingNode):
            for child_key, child_value in node.value:
                stack.append(child_key)
                stack.append(child_value)
        elif isinstance(node, SequenceNode):
            stack.extend(node.value)
    return False


def _last_value_end(node: Node) -> int:
    """Follow nested block collections to the last scalar or flow value."""
    while isinstance(node, (MappingNode, SequenceNode)) and not node.flow_style:
        child = node.value[-1][1] if isinstance(node, MappingNode) else node.value[-1]
        if _start(child) <= _start(node):
            break  # An alias points back to its anchor.
        node = child
    return _end(node)


def _collection_end(source: str, node: Node) -> int:
    """Trim the next key's comments without trimming the last nested value."""
    end = _end(node)
    last_value_end = _last_value_end(node)
    while end > last_value_end and source[end - 1] == "\n":
        line = source.rfind("\n", 0, end - 1) + 1
        if line < last_value_end or (
            source[line:end].strip() and not source[line:end].startswith("#")
        ):
            break
        end = line
    return end


def _yaml_root(source: str, parser: YAML | None = None) -> _YamlRoot:
    """Read source spans without constructing YAML values."""
    root = (parser or YAML(typ="safe", pure=True)).compose(source)
    if root is not None and not isinstance(root, MappingNode):
        raise TypeError("Expected a mapping")
    return root


def _yaml_entry(source: str, start: int, colon: int, value: Node) -> _YamlEntry:
    """Use scalar marks verbatim, including blank lines retained by |+ and >+."""
    value_start = _start(value)
    end = _end(value)
    if isinstance(value, ScalarNode):
        if value_start == end:
            end = colon + 1  # An implicit null can point at the following key.
        block = value.style in ("|", ">")
    else:
        end = _collection_end(source, value)
        block = isinstance(value, (MappingNode, SequenceNode)) and not value.flow_style
    block = block or "\n" in source[colon + 1 : min(value_start, end)]
    return _YamlEntry(
        start=start,
        colon=colon,
        end=end - int(source[end - 1] == "\n"),
        block=block,
    )


def _roundtrip_yaml(base: str, incoming: str, keys: tuple[str, ...]) -> str:
    """Keep scalar spelling, key order and receiver comments during shallow replacement."""
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.representer.add_representer(
        type(None),
        lambda emitter, _: emitter.represent_scalar("tag:yaml.org,2002:null", "null"),
    )
    target: MutableMapping[str, object] | None = yaml.load(base)
    donor: Mapping[str, object] = yaml.load(incoming) or {}
    if target is None:
        target = dict[str, object]()
    for key in keys:
        if key in donor:
            target[key] = donor[key]
        else:
            target.pop(key, None)
    if not target:
        return ""
    output = StringIO()
    yaml.dump(target, output)
    return output.getvalue()
