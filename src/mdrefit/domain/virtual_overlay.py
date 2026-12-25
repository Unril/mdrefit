"""Pure virtual entry overlay tracking creations, removals, relocations, and caches."""

from collections.abc import Iterable, Iterator
from operator import attrgetter, methodcaller

from ..errors import ConflictError, Reason
from .changes import Relocation
from .paths import (
    EditWorkspace,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VirtualTail,
    validate_glob,
    walk_filtered_tree,
)

__all__ = [
    "VirtualOverlay",
]


def _project_via_hops(origin_path: VfsPath, matched_hops: list[Relocation]) -> VfsPath:
    """Replay the exact relocation hops traversed by `_trace_origin` in forward order."""
    current = origin_path
    for move in reversed(matched_hops):
        src_len = len(move.source.parts)
        current = VfsPath((*move.destination.parts, *current.parts[src_len:]))
    return current


class VirtualOverlay:
    """Track virtual file creations, removals, relocations, and cached workspace lookups."""

    def __init__(
        self,
        workspace: EditWorkspace,
        *,
        include_ignored_glob: str | None = None,
    ) -> None:
        """Initialize an empty physical-entry overlay layered over workspace."""
        self._workspace = workspace
        self._include_ignored_glob = validate_glob(include_ignored_glob)
        self.created: set[VfsPath] = set()
        self.staged_dirs: set[VfsPath] = set()
        self.removed: set[VfsPath] = set()
        self.cleaned_directories: list[VfsPath] = []
        self.created_directories: list[VfsPath] = []
        self.removed_directories: list[VfsPath] = []
        self.relocations: list[Relocation] = []
        self._text_cache: dict[VfsPath, str] = {}
        self._listings_cache: dict[tuple[VfsPath, bool], tuple[VfsEntry, ...]] = {}

    def _trace_origin(self, path: VfsPath) -> tuple[VfsPath | None, list[Relocation]]:
        """Map a staged path back through active relocations and record traversed hops."""
        hops: list[Relocation] = []
        for move in reversed(self.relocations):
            if path.has_prefix(move.destination):
                path = VfsPath(
                    (*move.source.parts, *path.parts[len(move.destination.parts) :])
                )
                hops.append(move)
            elif path.has_prefix(move.source):
                return None, hops
        return path, hops

    def origin_of(self, path: VfsPath) -> VfsPath | None:
        """Map a staged path back through active relocations, or None if moved away."""
        return self._trace_origin(path)[0]

    def _new_paths(self) -> Iterator[VfsPath]:
        """Yield draft-created files, directories, and active relocation destination roots."""
        yield from self.created
        yield from self.staged_dirs
        for move in self.relocations:
            yield move.destination

    def _lookup(self, path: VfsPath, *, include_aliases: bool) -> VfsEntry | None:
        """Resolve a physical path across overlay state and workspace, optionally returning aliases."""
        if path in self.removed:
            return None
        if path in self.staged_dirs:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if path in self.created:
            return VfsEntry(path, path.file_kind)
        origin, matched_hops = self._trace_origin(path)
        if origin is None:
            return None
        entry = (
            self._workspace.occupied_entry(origin)
            if include_aliases
            else self._workspace.resolve(origin)
        )
        if entry is not None:
            return VfsEntry(
                path
                if entry.path == origin
                else _project_via_hops(entry.path, matched_hops),
                entry.kind,
            )
        if any(new.has_prefix(path) and new != path for new in self._new_paths()):
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        return None

    def resolve_physical(self, path: VfsPath) -> VfsEntry | None:
        """Resolve a physical VfsPath across removals, creations, relocations, and workspace."""
        return self._lookup(path, include_aliases=False)

    def occupied_entry(self, path: VfsPath) -> VfsEntry | None:
        """Return any overlay or workspace entry occupying path, including case aliases."""
        return self._lookup(path, include_aliases=True)

    def list_physical(
        self, path: VfsPath, *, include_ignored: bool = True
    ) -> tuple[VfsEntry, ...]:
        """Return sorted direct physical entries under path across overlay and workspace."""
        origin = self.origin_of(path)
        discovered = {
            path.child(candidate.parts[len(path.parts)])
            for candidate in self._new_paths()
            if candidate.has_prefix(path) and len(candidate.parts) > len(path.parts)
        }
        if (
            origin is not None
            and (entry := self._workspace.resolve(origin)) is not None
            and entry.kind == VfsEntryKind.DIRECTORY
        ):
            key = (origin, include_ignored)
            if key not in self._listings_cache:
                self._listings_cache[key] = self._workspace.list_children(
                    origin,
                    include_ignored=include_ignored,
                    include_ignored_glob=None
                    if include_ignored
                    else self._include_ignored_glob,
                )
            discovered.update(
                path.child(child.path.parts[-1]) for child in self._listings_cache[key]
            )
        return tuple(
            item
            for candidate in sorted(discovered, key=methodcaller("as_posix"))
            if (item := self.resolve_physical(candidate)) is not None
        )

    def blocked_parent(self, path: VfsPath) -> bool:
        """Return True when path is occupied by a non-directory or a different-case alias."""
        entry = self.occupied_entry(path)
        return entry is not None and (
            entry.kind != VfsEntryKind.DIRECTORY or entry.path != path
        )

    def vacant_ancestor(
        self, physical: VfsPath, source_file: VfsPath | None
    ) -> VfsPath:
        """Return the nearest occupied ancestor unless target or parent collides; source_file may match."""
        occupied = self.occupied_entry(physical)
        if occupied is not None and (
            source_file is None or occupied.path != source_file
        ):
            raise ConflictError(Reason.OCCUPIED, "Destination aliases an existing path")
        ancestor = physical.parent
        while True:
            if self.blocked_parent(ancestor):
                raise ConflictError(
                    Reason.OCCUPIED, "Destination ancestor is a file or alias"
                )
            if self.occupied_entry(ancestor) is not None:
                return ancestor
            if not ancestor.parts:
                break
            ancestor = ancestor.parent
        raise ConflictError(
            Reason.MISSING, "Destination has no observed workspace ancestor"
        )

    def split_path(self, path: VfsPath) -> tuple[VfsPath, VfsEntry | None, VirtualTail]:
        """Split path at the first file or missing prefix, rejecting invalid or indexed segments."""
        if not path.parts:
            return VfsPath(), self.resolve_physical(VfsPath()), VirtualTail()
        current = VfsPath()
        for index, part in enumerate(path.parts):
            if not part.is_physical:
                raise ConflictError(Reason.CONSTRAINT, f"Invalid virtual path: {path}")
            candidate = current.child(part)
            entry = self.resolve_physical(candidate)
            if entry is None:
                physical, inner = path.split_virtual(start=index + 1)
                return physical, None, inner
            if entry.kind != VfsEntryKind.DIRECTORY:
                return candidate, entry, VirtualTail(path.parts[index + 1 :])
            current = candidate
        return current, self.resolve_physical(current), VirtualTail()

    def is_ignored(self, path: VfsPath) -> bool:
        """Check base ignore rules against path's origin; return False when no origin exists."""
        origin = self.origin_of(path)
        return origin is not None and self._workspace.is_ignored(origin)

    def is_discovered(self, path: VfsPath) -> bool:
        """Report whether path is eligible for workspace discovery under ignore and bypass rules."""
        return not self.is_ignored(path) or (
            self._include_ignored_glob is not None
            and path.matches_glob(
                self._include_ignored_glob,
                case_insensitive=self._workspace.case_insensitive,
            )
        )

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths refer to the same tracked entry."""
        origin_a = self.origin_of(first)
        origin_b = self.origin_of(second)
        if origin_a is None or origin_b is None:
            return False
        return self._workspace.is_same_entry(origin_a, origin_b)

    def validate_relocations(self, pairs: tuple[tuple[VfsPath, VfsPath], ...]) -> None:
        """Delegate grouped physical relocation validation to the backing workspace."""
        self._workspace.validate_relocations(pairs)

    def verify_vacant_file(self, path: VfsPath) -> None:
        """Require a path to be unoccupied with an observed ancestor directory."""
        path.physical_parts()
        if self.occupied_entry(path) is not None:
            raise ConflictError(Reason.OCCUPIED, f"Target path was recreated: {path}")
        self.vacant_ancestor(path, None)

    def cleanup_empty_removed_dirs(self, absent_paths: Iterable[VfsPath]) -> None:
        """Mark ancestor directories removed once removals leave them empty in the overlay."""
        for path in sorted(set(absent_paths), key=lambda item: -len(item.parts)):
            if any(
                removed.has_prefix(path) and removed != path for removed in self.removed
            ) and not self.list_physical(path, include_ignored=True):
                self.removed.add(path)
                self.cleaned_directories.append(path)

    def mark_empty_created_dirs_removed(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> tuple[VfsPath, ...]:
        """Mark still-owned empty created directories removed bottom-up and return them."""
        removed: list[VfsPath] = []
        for path in sorted(cleanup_dirs, key=lambda item: -len(item.parts)):
            entry = self.resolve_physical(path)
            if entry is None or entry.kind != VfsEntryKind.DIRECTORY:
                continue
            if not self.list_physical(path, include_ignored=True):
                self.removed.add(path)
                self.cleaned_directories.append(path)
                removed.append(path)
        return tuple(removed)

    def read_bytes(self, physical: VfsPath) -> bytes:
        """Read raw bytes for a physical file through the overlay and guard its revision."""
        origin = self.origin_of(physical)
        if origin is None:
            raise ConflictError(Reason.MISSING, f"Physical entry missing: {physical}")
        return self._workspace.read_bytes(origin)

    def read_workspace_text(self, physical: VfsPath) -> str:
        """Read and cache unparsed text for physical from the backing workspace."""
        origin = self.origin_of(physical)
        if origin is None:
            raise ConflictError(Reason.MISSING, f"Document origin missing: {physical}")
        if origin not in self._text_cache:
            self._text_cache[origin] = self._workspace.read_text(origin)
        return self._text_cache[origin]

    def cached_text_for(self, path: VfsPath) -> str | None:
        """Return cached workspace text for path's origin if previously loaded."""
        origin = self.origin_of(path)
        return self._text_cache.get(origin) if origin is not None else None

    def walk_physical(
        self, root: VfsPath, *, include_ignored: bool = True
    ) -> Iterator[VfsEntry]:
        """Walk overlay physical entries under root in sorted depth-first order."""
        pattern = self._include_ignored_glob
        ci = self._workspace.case_insensitive
        return walk_filtered_tree(
            root,
            resolve=self.resolve_physical,
            path_of=attrgetter("path"),
            is_dir=lambda entry: entry.kind == VfsEntryKind.DIRECTORY,
            children=lambda path: self.list_physical(
                path, include_ignored=include_ignored
            ),
            is_ignored=self.is_ignored,
            include_ignored=include_ignored,
            match_ignored=(
                (lambda path: path.matches_glob(pattern, case_insensitive=ci))
                if pattern is not None
                else None
            ),
            descend_ignored=(
                (lambda path: path.glob_may_match_under(pattern, case_insensitive=ci))
                if pattern is not None
                else None
            ),
        )
