"""Cache ancestor and per-directory .gitignore parsers for one storage session."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["igittigitt"]

import re
from collections.abc import Mapping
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
        fold_case: bool,
        view: VirtualWorkspace | None = None,
    ) -> None:
        """Bind the cache to a canonical disk root or snapshot file mapping."""
        self._root = source if isinstance(source, Path) else None
        self._snapshot_files = None if isinstance(source, Path) else source
        self._view = view
        self._fold_case = fold_case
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

    def _new_parser(self) -> IgnoreParser:
        return IgnoreParser(fold_case=self._fold_case)

    @cached_property
    def _ancestor_parser(self) -> IgnoreParser | None:
        """Evaluate and cache repository ancestor ignore rules above the workspace root."""
        parser = self._new_parser()
        if self._root is None:
            return parser
        ancestors: list[Path] = []
        current = self._root
        while current != current.parent and not (current / ".git").exists():
            current = current.parent
            ancestors.append(current)
        for parent in reversed(ancestors):
            if parser.match(parent, is_dir=True):
                return None
            lines = _read_ignore_file(parent)
            if lines:
                _apply_ignore_rules(parser, lines, parent, parent / ".gitignore")
        return None if parser.match(self._root, is_dir=True) else parser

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

    def _parser_for_parent(
        self, parent: PurePosixPath, opt_in: PurePosixPath | None
    ) -> IgnoreParser | None:
        """Share compiled rules down each branch until a directory adds its own."""
        if opt_in is not None and not parent.is_relative_to(opt_in):
            opt_in = None
        pending: list[PurePosixPath] = []
        current = parent
        while (current, opt_in) not in self._parsers:
            pending.append(current)
            if current == opt_in or current == current.parent:
                parser = self._ancestor_parser if opt_in is None else self._new_parser()
                break
            current = current.parent
        else:
            parser = self._parsers[current, opt_in]
        for ancestor in reversed(pending):
            if parser is not None:
                parser = self._inherit_rules(parser, ancestor, opt_in)
            self._parsers[ancestor, opt_in] = parser
        return parser

    def _inherit_rules(
        self,
        parser: IgnoreParser,
        ancestor: PurePosixPath,
        opt_in: PurePosixPath | None,
    ) -> IgnoreParser | None:
        """Prune ignored directories before reading their local rules."""
        base = self._root if self._root is not None else _SNAPSHOT_ROOT
        directory = base / ancestor
        if ancestor != opt_in and parser.match(directory, is_dir=True):
            return None
        lines = self._rules_for_dir(ancestor)
        if not lines:
            return parser
        child = self._new_parser()
        child.rules.extend(parser.rules)
        source = directory if self._root is not None else ancestor
        _apply_ignore_rules(child, lines, directory, source / ".gitignore")
        return child

    @cachedmethod(attrgetter("_ignored"), key=_ignored_key)
    def is_ignored(
        self, path: PurePosixPath, *, is_dir: bool, opt_in: PurePosixPath | None = None
    ) -> bool:
        """Apply inherited ignore rules unless an explicit root limits them to its subtree."""
        if path == opt_in:
            return False
        parser = self._parser_for_parent(path.parent, opt_in)
        if parser is None:
            return True
        base = self._root if self._root is not None else _SNAPSHOT_ROOT
        return parser.match(base / path, is_dir=is_dir)
