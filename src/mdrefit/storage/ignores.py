"""Cache ancestor and per-directory .gitignore parsers for one storage session."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["igittigitt"]

import os
import re
from collections.abc import Iterable, Mapping
from functools import cached_property
from operator import attrgetter
from pathlib import Path, PurePath, PurePosixPath

from cachetools import cachedmethod
from igittigitt import IgnoreParser

from ..common import check_file_size
from ..domain.text import is_escaped
from ..domain.workspace import VfsEntryKind, VirtualWorkspace
from ..errors import StorageError, StorageErrorCode
from .workspace import matches_read_spelling, path_to_vfs

__all__ = ["IgnoreCache"]

_SNAPSHOT_ROOT = Path("/")


def _parse_ignore_lines(raw: bytes, path: PurePath) -> tuple[str, ...]:
    """Decode UTF-8 .gitignore bytes into lines, rejecting malformed trailing escapes."""
    try:
        lines = tuple(raw.decode("utf-8-sig").splitlines())
        for line in lines:
            # igittigitt silently discards incomplete escapes. An edit scan
            # must report a broken exclusion before it can expose files.
            if not line.startswith("#") and is_escaped(line, len(line)):
                raise ValueError("incomplete escape in ignore rule")
    except ValueError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"Cannot read {path}: {error}"
        ) from error
    return lines


def _read_ignore_file(base: Path) -> tuple[str, ...]:
    """Follow a readable .gitignore just as projected views do."""
    path = base / ".gitignore"
    if not path.is_file():
        return ()
    try:
        if not matches_read_spelling(base, PurePosixPath(path.name)):
            return ()
        check_file_size(path.stat().st_size)
        raw = path.read_bytes()
    except OSError as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"Cannot read {path}: {error}"
        ) from error
    return _parse_ignore_lines(raw, path)


def _apply_ignore_rules(
    parser: IgnoreParser, lines: tuple[str, ...], directory: Path, source_path: PurePath
) -> None:
    """Add validated .gitignore lines to parser, wrapping regex errors as StorageError."""
    try:
        for line in lines:
            parser.add_rule(line, directory)
    except (ValueError, re.error) as error:
        raise StorageError(
            StorageErrorCode.IO_ERROR, f"Cannot read {source_path}: {error}"
        ) from error


def _ignored_key(
    _self: IgnoreCache,
    path: PurePosixPath,
    *,
    is_dir: bool,
    opt_in: PurePosixPath | None = None,
) -> tuple[PurePosixPath, bool, PurePosixPath | None]:
    return (path, is_dir, opt_in)


class IgnoreCache:
    """Cache ancestor and per-directory .gitignore parsers for one storage session."""

    def __init__(
        self,
        source: Path | Mapping[PurePosixPath, bytes],
        *,
        view: VirtualWorkspace | None = None,
    ) -> None:
        """Bind the cache to a canonical disk root or snapshot file mapping."""
        self._root = source if isinstance(source, Path) else None
        self._snapshot_files = None if isinstance(source, Path) else source
        self._view = view
        self._dir_rules: dict[PurePosixPath, tuple[str, ...]] = {}
        self._parsers: dict[
            tuple[PurePosixPath, PurePosixPath | None], IgnoreParser | None
        ] = {}
        self._ignored: dict[tuple[PurePosixPath, bool, PurePosixPath | None], bool] = {}

    @cached_property
    def _snapshot_rules(self) -> dict[PurePosixPath, bytes]:
        assert self._snapshot_files is not None
        return {
            path: raw
            for path, raw in self._snapshot_files.items()
            if path.name == ".gitignore"
        }

    @cached_property
    def _ancestor_state(
        self,
    ) -> tuple[bool, tuple[tuple[Path, tuple[str, ...]], ...]]:
        """Evaluate and cache repository ancestor ignore rules above the workspace root."""
        if self._root is None:
            return False, ()
        ancestors: list[Path] = []
        current = self._root
        while current != current.parent and not (current / ".git").exists():
            current = current.parent
            ancestors.append(current)
        parser = IgnoreParser(fold_case=os.name == "nt")
        loaded: list[tuple[Path, tuple[str, ...]]] = []
        for parent in reversed(ancestors):
            if parser.match(parent, is_dir=True):
                return True, ()
            lines = _read_ignore_file(parent)
            if lines:
                _apply_ignore_rules(parser, lines, parent, parent / ".gitignore")
                loaded.append((parent, lines))
        return parser.match(self._root, is_dir=True), tuple(loaded)

    @cachedmethod(attrgetter("_dir_rules"))
    def _rules_for_dir(self, directory: PurePosixPath) -> tuple[str, ...]:
        """Return cached validated .gitignore lines for one workspace directory."""
        path = directory / ".gitignore"
        if self._view is not None:
            target = path_to_vfs(path)
            # Match _read_ignore_file's is_file() on dangling symlinks; read_bytes still propagates IO_ERROR.
            entry = self._view.resolve(target, on_skipped=lambda _path, _reason: None)
            if (
                entry is None
                or entry.path != target
                or entry.kind is VfsEntryKind.DIRECTORY
            ):
                return ()
            return _parse_ignore_lines(self._view.read_bytes(entry.path), path)
        if self._root is not None:
            return _read_ignore_file(self._root / directory)
        raw = self._snapshot_rules.get(path)
        return () if raw is None else _parse_ignore_lines(raw, path)

    def _build_parser(
        self,
        ancestors: Iterable[PurePosixPath],
        *,
        seed_rules: tuple[tuple[Path, tuple[str, ...]], ...] = (),
        skip_match_on: PurePosixPath | None = None,
    ) -> IgnoreParser | None:
        """Assemble an IgnoreParser over ancestors, returning None if an ancestor is ignored."""
        parser = IgnoreParser(fold_case=os.name == "nt")
        for directory, lines in seed_rules:
            _apply_ignore_rules(parser, lines, directory, directory / ".gitignore")
        base = self._root if self._root is not None else _SNAPSHOT_ROOT
        for ancestor in ancestors:
            directory = base / ancestor
            if ancestor != skip_match_on and parser.match(directory, is_dir=True):
                return None
            lines = self._rules_for_dir(ancestor)
            if lines:
                source_path = (
                    directory / ".gitignore"
                    if self._root is not None
                    else ancestor / ".gitignore"
                )
                _apply_ignore_rules(parser, lines, directory, source_path)
        return parser

    @cachedmethod(attrgetter("_parsers"))
    def _parser_for_parent(
        self, parent: PurePosixPath, opt_in: PurePosixPath | None
    ) -> IgnoreParser | None:
        """Cache by exact case-sensitive PurePosixPath spelling."""
        ancestors = (*reversed(parent.parents), parent)
        if opt_in is None:
            root_ignored, ancestor_rules = self._ancestor_state
            if root_ignored:
                return None
            return self._build_parser(ancestors, seed_rules=ancestor_rules)
        subtree = (
            ancestor
            for ancestor in ancestors
            if len(ancestor.parts) >= len(opt_in.parts)
        )
        return self._build_parser(subtree, skip_match_on=opt_in)

    @cachedmethod(attrgetter("_ignored"), key=_ignored_key)
    def is_ignored(
        self, path: PurePosixPath, *, is_dir: bool, opt_in: PurePosixPath | None = None
    ) -> bool:
        """Apply inherited ignore rules unless an explicit root limits them to its subtree."""
        parser = self._parser_for_parent(path.parent, opt_in)
        if parser is None:
            return True
        base = self._root if self._root is not None else _SNAPSHOT_ROOT
        return parser.match(base / path, is_dir=is_dir)
