"""Pure virtual entry overlay tracking creations, removals, relocations, and caches."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..common import check_file_size
from ..errors import ConflictError, Reason
from .changes import Relocation, net_relocations
from .paths import VfsPath, VirtualTail
from .text import FileTextFormat
from .workspace import (
    DEFAULT_LISTING,
    EditWorkspace,
    LinkPolicy,
    ListingOptions,
    VfsEntry,
    VfsEntryKind,
    projected_children,
    projected_is_ignored,
    walk_tree,
)

__all__ = [
    "ALL_ENTRIES",
    "DraftFile",
    "DraftWorkspace",
    "VirtualOverlay",
]


type _Hops = list[tuple[int, Relocation]]


def _project_via_hops(entry: VfsEntry, matched_hops: _Hops) -> VfsEntry:
    """Keep the observed spelling under moved directories and classify the final filename."""
    if not matched_hops:
        return entry
    current = entry.path
    for _, move in reversed(matched_hops):
        current = current.rebased(move.source, onto=move.destination)
    kind = (
        entry.kind
        if entry.kind is VfsEntryKind.DIRECTORY
        else VfsEntryKind.for_file(current)
    )
    return VfsEntry(current, kind, entry.size)


class _RemovalKind(StrEnum):
    """Distinguish explicit file/directory removals from undo-time empty-dir cleanup."""

    FILE = "file"
    DIRECTORY = "directory"
    CLEANED = "cleaned"


@dataclass(frozen=True, slots=True)
class _RemovedEntry:
    kind: _RemovalKind
    original: VfsPath | None = None


class VirtualOverlay:
    """Track virtual file creations, removals, relocations, and cached workspace lookups."""

    def __init__(self, workspace: EditWorkspace) -> None:
        self.workspace = workspace
        self._created: set[VfsPath] = set()
        self._removed: dict[VfsPath, _RemovedEntry] = {}
        self._created_directories: dict[VfsPath, None] = {}
        self._relocations: list[Relocation] = []
        self._superseded_removals: dict[VfsPath, dict[VfsPath, _RemovedEntry]] = {}
        self._text_cache: dict[VfsPath, str] = {}
        self._staged: dict[tuple[str, ...], VfsEntry] | None = None
        self._version = 0

    @property
    def created(self) -> frozenset[VfsPath]:
        """Read-only view of files created in this draft."""
        return frozenset(self._created)

    @property
    def removed(self) -> frozenset[VfsPath]:
        """Read-only view of files and directories removed in this draft."""
        return frozenset(self._removed)

    @property
    def cleaned_directories(self) -> tuple[VfsPath, ...]:
        """Read-only view of pre-relocation empty directories cleaned during reversal."""
        return tuple(
            entry.original
            for entry in self._removed.values()
            if entry.kind is _RemovalKind.CLEANED and entry.original is not None
        )

    @property
    def created_directories(self) -> tuple[VfsPath, ...]:
        """Read-only view of directories explicitly created in this draft."""
        return tuple(self._created_directories)

    @property
    def relocations(self) -> tuple[Relocation, ...]:
        """Read-only view of active relocations recorded in this draft."""
        return tuple(self._relocations)

    @property
    def version(self) -> int:
        """Monotonic counter incremented on every overlay mutation."""
        return self._version

    def _invalidate_staged(self) -> None:
        self._staged = None
        self._version += 1

    @property
    def changed(self) -> bool:
        """A renamed, created or removed entry can change ignore rules."""
        return bool(
            self._relocations
            or self._created
            or self._removed
            or self._created_directories
        )

    def validate_publishable(self) -> None:
        """Reject net kind changes, including files used as implicit parents."""
        if not self._removed:
            return
        staged = self._staged_entries()
        for path, removed in self._removed.items():
            entry = staged.get(self.workspace.path_key(path))
            if entry is None or removed.kind is _RemovalKind.CLEANED:
                continue
            was_dir = removed.kind is _RemovalKind.DIRECTORY
            if was_dir != (entry.kind is VfsEntryKind.DIRECTORY):
                before, after = (
                    ("directory", "file") if was_dir else ("file", "directory")
                )
                raise ConflictError(
                    Reason.CONSTRAINT,
                    f"Cannot replace removed {before} {path} with a {after} in one edit. Use separate edits.",
                )

    def _origin_kind(self, path: VfsPath) -> VfsEntryKind | None:
        """Resolve the backing workspace entry kind at path's pre-relocation origin."""
        origin = self.origin_of(path)
        entry = self.workspace.resolve(origin) if origin is not None else None
        return entry.kind if entry is not None else None

    def create_file(self, path: VfsPath) -> None:
        """Make a new or restored file visible even after an earlier removal."""
        # A staged replacement hides the deletion only until it moves away.
        self._created.add(path)
        self._added(path)

    def remove_file(self, path: VfsPath) -> None:
        """Hide the file and stop advertising it as a new child."""
        was_created = path in self._created
        self._created.discard(path)
        if was_created:
            kind = self._origin_kind(path)
            if kind is None or kind is VfsEntryKind.DIRECTORY:
                self._invalidate_staged()
                return
        self._removed.setdefault(path, _RemovedEntry(_RemovalKind.FILE))
        self._invalidate_staged()

    def create_directory(self, path: VfsPath) -> None:
        """Make a restored directory visible and schedule explicit creation."""
        self._created_directories[path] = None
        self._added(path)

    def mark_cleaned(self, path: VfsPath) -> None:
        """Hide an empty directory owned by the edit during reversal."""
        self._removed.setdefault(
            path, _RemovedEntry(_RemovalKind.CLEANED, original=path)
        )
        self._invalidate_staged()

    def remove_directory(self, path: VfsPath) -> None:
        """Hide the directory and schedule explicit deletion when backed by a real directory."""
        was_created = path in self._created_directories
        self._created_directories.pop(path, None)
        if was_created and self._origin_kind(path) is not VfsEntryKind.DIRECTORY:
            self._invalidate_staged()
            return
        existing = self._removed.get(path)
        if existing is None or existing.kind is not _RemovalKind.FILE:
            self._removed[path] = _RemovedEntry(_RemovalKind.DIRECTORY)
        self._invalidate_staged()

    @property
    def removed_files(self) -> frozenset[VfsPath]:
        """Separate removed files from explicit and cleanup directory removals."""
        return frozenset(
            path
            for path, entry in self._removed.items()
            if entry.kind is _RemovalKind.FILE and path not in self._created
        )

    def _mask_destination_removals(self, destination: VfsPath) -> None:
        """A chain and its last hop occupy the same destination but have different sources."""
        dropped = {
            path: entry
            for path, entry in self._removed.items()
            if path.has_prefix(destination)
        }
        if not dropped:
            return
        for path in dropped:
            del self._removed[path]
        self._superseded_removals.setdefault(destination, {}).update(dropped)

    def _restore_superseded(self, destination: VfsPath) -> None:
        """Restore masked removals once the destination is vacated."""
        self._removed.update(self._superseded_removals.pop(destination, {}))

    def _remap_removals(self, move: Relocation) -> None:
        # A vacated replacement tree must not mask incoming entries of the same name.
        self._removed = {
            move.apply(path): entry
            for path, entry in self._removed.items()
            if not path.has_prefix(move.destination)
        }

    def cancel_removed_move(self, path: VfsPath) -> None:
        """Charge a deleted tree to its original address before another move reuses the name."""
        original = path
        vacated: list[VfsPath] = []
        _, hops = self._trace_origin(path)
        for index, move in hops:
            if move.destination != original:
                break  # Removing a child leaves its parent's move intact.
            # Equal moves can belong to different files. Hops are newest first.
            self._relocations.pop(index)
            vacated.append(original)
            original = move.source
        if original != path:
            self._remap_removals(Relocation(source=path, destination=original))
        for destination in vacated:
            self._restore_superseded(destination)
        if vacated:
            for move in net_relocations(self._relocations):
                self._mask_destination_removals(move.destination)
        self._invalidate_staged()

    def cancel_created_moves(self, owned: tuple[VfsPath, ...]) -> None:
        """Undo an implicit parent's creation by deleting owned children at their live addresses."""
        for move in reversed(self.relocations):
            if self.origin_of(move.destination) in owned:
                self.cancel_removed_move(move.destination)

    def _has_physical_source(self, path: VfsPath) -> bool:
        """Only surviving disk entries can carry removals through a physical rename."""
        if path in self._created or path in self._created_directories:
            return False
        if any(
            entry.kind is not _RemovalKind.CLEANED and path.has_prefix(removed)
            for removed, entry in self._removed.items()
        ):
            return False
        # A parent created implicitly by inserting a child has no disk entry either.
        return self._origin_kind(path) is not None

    def relocate_entries(self, move: Relocation) -> None:
        """Carry staged descendants, including prior deletions, to their final addresses."""
        # Check both orderings before a later removal can erase either move.
        if any(move.overlaps_subtree(prior) for prior in self._relocations):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Cannot move entries into or out of a relocated directory. Use separate edits.",
            )
        if self._has_physical_source(move.source):
            self._mask_destination_removals(move.destination)
            self._remap_removals(move)
            self._relocations.append(move)
        self._created = {move.apply(path) for path in self._created}
        self._created_directories = dict.fromkeys(
            move.apply(path) for path in self._created_directories
        )
        for prior in list(self._superseded_removals):
            if prior.has_prefix(move.source):
                self._restore_superseded(prior)
        self._invalidate_staged()

    def _trace_origin(self, path: VfsPath) -> tuple[VfsPath | None, _Hops]:
        """Return the original path and the exact positions of its moves, newest first."""
        hops: _Hops = []
        for index in reversed(range(len(self._relocations))):
            move = self._relocations[index]
            if path.has_prefix(move.destination):
                path = path.rebased(move.destination, onto=move.source)
                hops.append((index, move))
            elif path.has_prefix(move.source):
                return None, hops
        return path, hops

    def origin_of(self, path: VfsPath) -> VfsPath | None:
        """Map a staged path back through active relocations, or None if moved away."""
        return self._trace_origin(path)[0]

    def _new_paths(self) -> Iterator[VfsPath]:
        """Yield draft-created files, directories, and active relocation destination roots."""
        yield from self._created
        yield from self._created_directories
        for move in net_relocations(self._relocations):
            yield move.destination

    def _staged_entry_kind(self, path: VfsPath) -> VfsEntryKind:
        if path in self._created_directories:
            return VfsEntryKind.DIRECTORY
        if path in self._created:
            return VfsEntryKind.for_file(path)
        origin = self.origin_of(path)
        resolved = self.workspace.resolve(origin) if origin is not None else None
        if resolved is not None and resolved.kind is VfsEntryKind.DIRECTORY:
            return VfsEntryKind.DIRECTORY
        return VfsEntryKind.for_file(path)

    def _added(self, path: VfsPath) -> None:
        """Extend an active index on insertion. Moves and removals invalidate it."""
        self._version += 1
        if self._staged is not None:
            self._index_path(self._staged, path)

    def _index_path(
        self, index: dict[tuple[str, ...], VfsEntry], path: VfsPath
    ) -> None:
        key = self.workspace.path_key(path)
        index[key] = VfsEntry(path, self._staged_entry_kind(path))
        for parent in path.parent.prefixes():
            prefix = key[: len(parent.parts)]
            if prefix in index:
                break
            index[prefix] = VfsEntry(parent, VfsEntryKind.DIRECTORY)

    def _staged_entries(self) -> dict[tuple[str, ...], VfsEntry]:
        """Index exact spellings and implicit parents by their prospective disk names."""
        if self._staged is None:
            self._staged = {}
            for path in self._new_paths():
                self._index_path(self._staged, path)
        return self._staged

    def _resolve_origin_entry(
        self,
        origin: VfsPath,
        matched_hops: _Hops,
        *,
        include_aliases: bool,
        on_skipped: Callable[[VfsPath, str], None] | None,
    ) -> VfsEntry | None:
        entry = (
            self.workspace.occupied_entry(origin)
            if include_aliases
            else self.workspace.resolve(origin, on_skipped=on_skipped)
        )
        if entry is None:
            return None
        projected = _project_via_hops(entry, matched_hops)
        if (
            include_aliases
            and entry.path != origin
            and (
                projected.path in self._removed
                or self.origin_of(projected.path) != entry.path
            )
        ):
            return None
        return projected

    def _lookup(
        self,
        path: VfsPath,
        *,
        include_aliases: bool,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a physical path across overlay state and workspace, optionally returning aliases."""
        if path in self._created_directories:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if path in self._created:
            return VfsEntry(path, VfsEntryKind.for_file(path))
        origin, matched_hops = (
            (None, []) if path in self._removed else self._trace_origin(path)
        )
        if origin is not None and (
            projected := self._resolve_origin_entry(
                origin,
                matched_hops,
                include_aliases=include_aliases,
                on_skipped=on_skipped,
            )
        ):
            return projected
        if not self.changed or path.is_external or not path.has_physical_spelling:
            return None
        entry = self._staged_entries().get(self.workspace.path_key(path))
        if entry is not None and (include_aliases or entry.path == path):
            return entry
        return None

    def deleted_directories(self) -> tuple[VfsPath, ...]:
        """Retain removed parents needed by final staged children."""
        parents = {
            parent for child in self._new_paths() for parent in child.parent.prefixes()
        }
        return tuple(
            path
            for path, entry in self._removed.items()
            if entry.kind is _RemovalKind.DIRECTORY
            and path not in parents
            and path not in self._created_directories
        )

    def resolve_physical(
        self, path: VfsPath, *, on_skipped: Callable[[VfsPath, str], None] | None = None
    ) -> VfsEntry | None:
        """Resolve a physical VfsPath across removals, creations, relocations, and workspace."""
        return self._lookup(path, include_aliases=False, on_skipped=on_skipped)

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any overlay or workspace entry occupying path, including case aliases."""
        return self._lookup(path, include_aliases=True)

    def staged_children(self, path: VfsPath) -> set[VfsPath]:
        """Include new descendants' implicit parent directories in direct listings."""
        return {
            path.child(candidate.parts[len(path.parts)])
            for candidate in self._new_paths()
            if candidate.is_descendant_of(path)
        }

    def vacant_ancestor(
        self, physical: VfsPath, source_file: VfsPath | None
    ) -> VfsPath:
        """Return the nearest occupied ancestor unless target or parent collides; source_file may match."""
        occupied = self.occupied_entry(physical)
        if occupied is not None and (
            source_file is None or occupied.path != source_file
        ):
            raise ConflictError(Reason.OCCUPIED, "Destination aliases an existing path")
        return self._nearest_directory(physical.parent)

    def _nearest_directory(self, ancestor: VfsPath) -> VfsPath:
        while True:
            entry = self.occupied_entry(ancestor)
            if entry is not None:
                if entry.kind == VfsEntryKind.DIRECTORY and entry.path == ancestor:
                    return ancestor
                raise ConflictError(
                    Reason.OCCUPIED, "Destination ancestor is a file or alias"
                )
            if not ancestor.parts:
                break
            ancestor = ancestor.parent
        raise ConflictError(
            Reason.MISSING, "Destination has no observed workspace ancestor"
        )

    def split_path(self, path: VfsPath) -> tuple[VfsPath, VfsEntry | None, VirtualTail]:
        """Split path at the first file or missing prefix, rejecting invalid or indexed segments."""
        current = VfsPath()
        for index, part in enumerate(path.parts):
            if not part.is_physical:
                raise ConflictError(Reason.CONSTRAINT, f"Invalid virtual path: {path}")
            candidate = current.child(part)
            entry = self.resolve_physical(candidate)
            if entry is None:
                physical, inner = path.split_virtual(start=index + 1)
                return physical, None, inner
            if entry.kind != VfsEntryKind.DIRECTORY or index + 1 == len(path.parts):
                return candidate, entry, VirtualTail(path.parts[index + 1 :])
            current = candidate
        return current, self.resolve_physical(current), VirtualTail()

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths refer to the same tracked entry."""
        if first in self._created or first in self._created_directories:
            return first == second
        if second in self._created or second in self._created_directories:
            return False
        if first in self._removed or second in self._removed:
            return False
        origin_a = self.origin_of(first)
        origin_b = self.origin_of(second)
        if origin_a is None or origin_b is None:
            return False
        return self.workspace.is_same_entry(origin_a, origin_b)

    def ensure_not_self_contained(
        self,
        source_dir: VfsPath,
        target_path: VfsPath,
        *,
        action: str = "merge",
    ) -> None:
        """Reject placing a directory into a path inside itself or its physical alias."""
        if target_path.has_prefix(source_dir) or any(
            self.is_same_entry(source_dir, VfsPath(target_path.parts[:depth]))
            for depth in range(len(target_path.parts) - 1, -1, -1)
        ):
            raise ConflictError(
                Reason.CONSTRAINT, f"Cannot {action} a directory into itself"
            )

    def verify_vacant_file(self, path: VfsPath) -> None:
        """Require a path to be unoccupied with an observed ancestor directory."""
        path.physical_parts()
        if self.occupied_entry(path) is not None:
            raise ConflictError(Reason.OCCUPIED, f"Target path was recreated: {path}")
        self._nearest_directory(path.parent)

    def read_bytes(self, physical: VfsPath) -> bytes:
        """Read raw bytes for a physical file through the overlay and guard its revision."""
        origin = self.origin_of(physical)
        if origin is None:
            raise ConflictError(Reason.MISSING, f"Physical entry missing: {physical}")
        return self.workspace.read_bytes(origin)

    def verify_workspace_text(self, path: VfsPath, expected: str) -> None:
        """Re-read an unchanged donor before recording a destructive merge."""
        origin = self.origin_of(path)
        if origin is not None and self.workspace.read_text(origin) != expected:
            raise ConflictError(Reason.MODIFIED, f"Merge donor changed: {path}")

    def read_workspace_text(self, physical: VfsPath) -> str:
        """Read and cache unparsed text for physical from the backing workspace."""
        origin = self.origin_of(physical)
        if origin is None:
            raise ConflictError(Reason.MISSING, f"Document origin missing: {physical}")
        if origin not in self._text_cache:
            self._text_cache[origin] = self.workspace.read_text(origin)
        return self._text_cache[origin]

    def cached_text_for(self, path: VfsPath) -> str | None:
        """Return cached workspace text for path's origin if previously loaded."""
        origin = self.origin_of(path)
        return self._text_cache.get(origin) if origin is not None else None


ALL_ENTRIES = ListingOptions(include_ignored=True)


@dataclass(frozen=True, slots=True)
class DraftFile:
    """One validated draft image. Raw files retain their exact bytes until edited."""

    content: str | bytes
    format_source: VfsPath | None = None

    def as_text(self) -> str:
        if isinstance(self.content, bytes):
            return FileTextFormat.decode(self.content)[0]
        return self.content

    def as_bytes(self, workspace: EditWorkspace) -> bytes:
        if isinstance(self.content, bytes):
            return self.content
        return workspace.encode_text(self.content, format_source=self.format_source)


class DraftWorkspace:
    """Read the current draft. Only query results need staged byte sizes."""

    def __init__(
        self,
        overlay: VirtualOverlay,
        files: Mapping[VfsPath, DraftFile],
        include_ignored_glob: str | None = None,
    ) -> None:
        self.overlay = overlay
        self.files = files
        self.include_ignored_glob = include_ignored_glob
        self._base: EditWorkspace | None = None
        self._base_version = -1
        self._ignored_cache: dict[VfsPath, bool] = {}

    @property
    def base(self) -> EditWorkspace:
        version = self.overlay.version
        if self._base is None or self._base_version != version:
            self._base = (
                self.overlay.workspace.for_projection(self)
                if self.overlay.changed
                else self.overlay.workspace
            )
            self._base_version = version
            self._ignored_cache.clear()
        return self._base

    def relative_input(self, path: VfsPath) -> VfsPath | None:
        """Staging changes content and names, never the workspace root."""
        return self.overlay.workspace.relative_input(path)

    def _with_size(self, entry: VfsEntry) -> VfsEntry:
        file = self.files.get(entry.path)
        return (
            entry if file is None else entry.with_staged_size(file.as_bytes(self.base))
        )

    def resolve(
        self, path: VfsPath, *, on_skipped: Callable[[VfsPath, str], None] | None = None
    ) -> VfsEntry | None:
        entry = self.overlay.resolve_physical(path, on_skipped=on_skipped)
        return self._with_size(entry) if entry else None

    def list_children(
        self, path: VfsPath, options: ListingOptions = DEFAULT_LISTING
    ) -> tuple[VfsEntry, ...]:
        return tuple(
            self._with_size(entry) for entry in self.list_physical(path, options)
        )

    def list_physical(
        self, path: VfsPath, options: ListingOptions
    ) -> tuple[VfsEntry, ...]:
        """Filter names without encoding staged text or loading file contents."""
        staged = self.overlay.staged_children(path)
        children: list[VfsEntry] = []
        origin = self.overlay.origin_of(path)
        original = (
            self.base.resolve(origin, on_skipped=options.on_skipped)
            if origin is not None
            else None
        )
        if original and original.kind is VfsEntryKind.DIRECTORY:
            if original.path != path:
                # The destination has its own ignore rules.
                staged.update(
                    path.child(entry.path.parts[-1])
                    for entry in self.base.list_children(
                        original.path,
                        ListingOptions(
                            include_ignored=True,
                            links=options.links,
                            on_skipped=options.on_skipped,
                        ),
                    )
                )
            else:
                children.extend(
                    self.base.list_children(
                        path,
                        options.for_base(
                            staged,
                            self.overlay.removed,
                            origin_of=self.overlay.origin_of,
                        ),
                    )
                )
        return projected_children(
            self.base,
            lambda child: self.overlay.resolve_physical(
                child, on_skipped=options.on_skipped
            ),
            children,
            staged,
            options,
        )

    def is_ignored(self, path: VfsPath) -> bool:
        base = self.base
        cached = self._ignored_cache.get(path)
        if cached is not None:
            return cached
        result = projected_is_ignored(base, self.overlay.resolve_physical(path))
        self._ignored_cache[path] = result
        return result

    def is_discovered(self, path: VfsPath) -> bool:
        return not self.is_ignored(path) or (
            self.include_ignored_glob is not None
            and path.matches_glob(
                self.include_ignored_glob, case_insensitive=self.base.case_insensitive
            )
        )

    def walk_physical(
        self,
        root: VfsPath,
        *,
        include_ignored: bool = True,
        links: LinkPolicy = "read",
    ) -> Iterator[VfsEntry]:
        """Listings select children. A bypass may traverse an excluded parent without yielding it."""
        options = ListingOptions(
            include_ignored=include_ignored,
            links=links,
            include_ignored_glob=self.include_ignored_glob,
        )
        entry = self.overlay.resolve_physical(root)
        if entry is None or not options.includes(
            self.base, root, is_dir=lambda: entry.kind is VfsEntryKind.DIRECTORY
        ):
            return
        pattern = None if include_ignored else self.include_ignored_glob

        def children(item: VfsEntry) -> tuple[VfsEntry, ...]:
            if item.kind is not VfsEntryKind.DIRECTORY:
                return ()
            if (
                pattern
                and self.is_ignored(item.path)
                and not item.path.glob_may_match_under(
                    pattern, case_insensitive=self.base.case_insensitive
                )
            ):
                return ()
            return self.list_physical(item.path, options)

        for item in walk_tree(entry, children):
            if (
                pattern
                and item.kind is VfsEntryKind.DIRECTORY
                and not self.is_discovered(item.path)
            ):
                continue
            yield item

    def read_bytes(self, path: VfsPath) -> bytes:
        file = self.files.get(path)
        if file is None:
            return self.overlay.read_bytes(path)
        raw = file.as_bytes(self.base)
        check_file_size(len(raw))
        return raw

    def read_text(self, path: VfsPath) -> str:
        if (file := self.files.get(path)) is not None:
            return file.as_text()
        return self.overlay.read_workspace_text(path)

    def cleanup_empty_removed_dirs(self, absent_paths: Iterable[VfsPath]) -> None:
        """Mark ancestor directories removed once removals leave them empty in the overlay."""
        for path in sorted(set(absent_paths), key=lambda item: -len(item.parts)):
            if any(
                removed.is_descendant_of(path) for removed in self.overlay.removed
            ) and not self.list_physical(path, ALL_ENTRIES):
                self.overlay.mark_cleaned(path)

    def mark_empty_created_dirs_removed(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> None:
        """Mark still-owned empty created directories removed bottom-up."""
        for path in sorted(cleanup_dirs, key=lambda item: -len(item.parts)):
            entry = self.overlay.resolve_physical(path)
            if entry is None or entry.kind != VfsEntryKind.DIRECTORY:
                continue
            if not self.list_physical(path, ALL_ENTRIES):
                self.overlay.mark_cleaned(path)

    def empty_cleanup_dirs(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> tuple[VfsPath, ...]:
        """Return the subset of owned created directories that are empty in this draft overlay."""
        return tuple(
            path for path in cleanup_dirs if not self.list_physical(path, ALL_ENTRIES)
        )
