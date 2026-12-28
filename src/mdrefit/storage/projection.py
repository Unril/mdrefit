"""Read a compiled batch as a workspace without publishing or copying untouched files."""

from collections.abc import Callable
from itertools import chain

from ..common import check_file_size
from ..domain.paths import VfsPath
from ..domain.text import decode_utf8_text
from ..domain.workspace import (
    DEFAULT_LISTING,
    EditWorkspace,
    ListingOptions,
    VfsEntry,
    VfsEntryKind,
    projected_children,
    projected_is_ignored,
)
from ..errors import StorageError, StorageErrorCode
from .batch import (
    CommittedFileAction,
    DirectoryAction,
    FileBatch,
    PhysicalEvidence,
)
from .workspace import path_to_vfs


def affected_files(evidence: PhysicalEvidence) -> tuple[VfsPath, ...]:
    """Recover surviving file paths from a committed edit without a projection."""
    paths = dict.fromkeys(
        path_to_vfs(move.map_path(member.path))
        for move in evidence.relocations
        for member in move.members
        if not member.is_directory
    )
    for item in evidence.files:
        path = path_to_vfs(item.path)
        # A refreshed move inventory includes new descendants. Only original members
        # keep their move position. Insert creations in the batch's write order.
        if item.action is not CommittedFileAction.MODIFIED:
            paths.pop(path, None)
        if item.action is not CommittedFileAction.DELETED:
            paths[path] = None
    return tuple(paths)


class ProjectedWorkspace:
    """Overlay only changed entries. Pure moves read bytes from their original paths."""

    def __init__(self, base: EditWorkspace, batch: FileBatch) -> None:
        self.base = base.for_projection(self)
        self._removed = {path_to_vfs(path) for path in batch.vacate}
        self._data: dict[VfsPath, bytes] = {}
        self._sources: dict[VfsPath, VfsPath] = {}
        self._directories: set[VfsPath] = set()
        self._index_moves(batch)
        for directory in batch.directories:
            path = path_to_vfs(directory.path)
            if directory.action == DirectoryAction.CREATE:
                self._directories.add(path)
            else:
                self._removed.add(path)
                self._directories.discard(path)
        added: set[VfsPath] = set()
        for item in batch.files:
            path = path_to_vfs(item.path)
            if item.after is None:
                self._removed.add(path)
                self._sources.pop(path, None)
            else:
                self._data[path] = item.after
                if item.before is None:
                    added.add(path)
        self._children: dict[VfsPath, set[VfsPath]] = {}
        self._index_children(added)

    def affected_files(self) -> tuple[VfsPath, ...]:
        """List surviving moves first, keeping a rewritten member in its original slot."""
        return tuple(dict.fromkeys(chain(self._sources, self._data)))

    def _index_moves(self, batch: FileBatch) -> None:
        for move in batch.relocations:
            for entry in move.members:
                src, dst = (
                    path_to_vfs(entry.path),
                    path_to_vfs(move.map_path(entry.path)),
                )
                self._removed.add(src)
                if entry.is_directory:
                    self._directories.add(dst)
                else:
                    self._sources[dst] = src

    def _index_children(self, added: set[VfsPath]) -> None:
        """Index new names and implicit parents. In-place edits retain live discovery order."""
        paths = added | self._sources.keys() | self._directories
        for path in paths:
            self._directories.update(path.parent.prefixes())
        for path in paths | self._directories:
            self._children.setdefault(path.parent, set()).add(path)

    def resolve(
        self, path: VfsPath, *, on_skipped: Callable[[VfsPath, str], None] | None = None
    ) -> VfsEntry | None:
        if path in self._directories:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if path in self._data:
            return VfsEntry(path, VfsEntryKind.for_file(path), len(self._data[path]))
        if path in self._sources:
            original = self.base.resolve(self._sources[path], on_skipped=on_skipped)
            return VfsEntry(
                path, VfsEntryKind.for_file(path), original.size if original else None
            )
        if path in self._removed:
            return None
        return self.base.resolve(path, on_skipped=on_skipped)

    def list_children(
        self, path: VfsPath, options: ListingOptions = DEFAULT_LISTING
    ) -> tuple[VfsEntry, ...]:
        staged = self._children.get(path, ())
        children: list[VfsEntry] = []
        if path not in self._removed and self.base.resolve(
            path, on_skipped=options.on_skipped
        ):
            live = self.base.list_children(
                path, options.for_base(staged, self._removed)
            )
            children = [
                entry.with_staged_size(self._data.get(entry.path)) for entry in live
            ]
        return projected_children(
            self.base,
            lambda child: self.resolve(child, on_skipped=options.on_skipped),
            children,
            staged,
            options,
        )

    def is_ignored(self, path: VfsPath) -> bool:
        return projected_is_ignored(self.base, self.resolve(path))

    def _source(self, path: VfsPath) -> VfsPath:
        if path in self._removed and path not in self._sources:
            raise StorageError(
                StorageErrorCode.IO_ERROR, f"Path does not exist: {path}"
            )
        return self._sources.get(path, path)

    def read_bytes(self, path: VfsPath) -> bytes:
        if path in self._data:
            raw = self._data[path]
            check_file_size(len(raw))
            return raw
        return self.base.read_bytes(self._source(path))

    def read_text(self, path: VfsPath) -> str:
        if (raw := self._data.get(path)) is not None:
            return decode_utf8_text(raw)[0]
        return self.base.read_text(self._source(path))
