"""Pure virtual entry overlay tracking creations, removals, relocations, and caches."""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property

from ..common import check_file_size
from ..errors import ConflictError, Reason
from .changes import Relocation, net_relocations
from .paths import VfsPath, VirtualTail
from .text import decode_utf8_text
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


def _project_via_hops(entry: VfsEntry, matched_hops: list[Relocation]) -> VfsEntry:
    """Keep the observed spelling under moved directories and classify the final filename."""
    if not matched_hops:
        return entry
    current = entry.path
    for move in reversed(matched_hops):
        src_len = len(move.source.parts)
        current = VfsPath((*move.destination.parts, *current.parts[src_len:]))
    kind = (
        entry.kind
        if entry.kind is VfsEntryKind.DIRECTORY
        else VfsEntryKind.for_file(current)
    )
    return VfsEntry(current, kind, entry.size)


class VirtualOverlay:
    """Track virtual file creations, removals, relocations, and cached workspace lookups."""

    def __init__(self, workspace: EditWorkspace) -> None:
        self.workspace = workspace
        self.created: set[VfsPath] = set()
        self.removed: set[VfsPath] = set()
        self.cleaned_directories: list[VfsPath] = []
        self.created_directories: dict[VfsPath, None] = {}
        self.removed_directories: list[VfsPath] = []
        self.relocations: list[Relocation] = []
        self._text_cache: dict[VfsPath, str] = {}

    @property
    def changed(self) -> bool:
        """A renamed, created or removed entry can change ignore rules."""
        return bool(
            self.relocations or self.created or self.removed or self.created_directories
        )

    def create_file(self, path: VfsPath) -> None:
        """Make a new or restored file visible even after an earlier removal."""
        self.removed.discard(path)
        self.created.add(path)

    def remove_file(self, path: VfsPath) -> None:
        """Hide the file and stop advertising it as a new child."""
        self.created.discard(path)
        self.removed.add(path)

    def create_directory(self, path: VfsPath) -> None:
        """Make a restored directory visible and schedule explicit creation."""
        self.removed.discard(path)
        self.created_directories[path] = None

    def mark_cleaned(self, path: VfsPath) -> None:
        """Hide an empty directory owned by the edit during reversal."""
        self.removed.add(path)
        self.cleaned_directories.append(path)

    def remove_directory(self, path: VfsPath) -> None:
        """Hide the directory and schedule explicit deletion."""
        self.created_directories.pop(path, None)
        self.removed.add(path)
        self.removed_directories.append(path)

    @property
    def removed_files(self) -> frozenset[VfsPath]:
        """Separate removed files from explicit and cleanup directory removals."""
        return frozenset(self.removed).difference(
            self.removed_directories, self.cleaned_directories
        )

    def _remap_removals(self, source: VfsPath, destination: VfsPath) -> None:
        projection = {source: destination}
        # A vacated replacement tree must not mask incoming entries of the same name.
        self.removed = {
            path.relocated(projection)
            for path in self.removed
            if not path.has_prefix(destination)
        }
        self.removed_directories = [
            path.relocated(projection)
            for path in self.removed_directories
            if not path.has_prefix(destination)
        ]

    def cancel_removed_move(self, path: VfsPath) -> None:
        """Charge a deleted tree to its original address before another move reuses the name."""
        original = path
        _, hops = self._trace_origin(path)
        for move in hops:
            if move.destination != original:
                break  # Removing a child leaves its parent's move intact.
            self.relocations.remove(move)
            original = move.source
        if original != path:
            self._remap_removals(path, original)

    def relocate_entries(self, move: Relocation) -> None:
        """Carry staged descendants, including prior deletions, to their final addresses."""
        # Check both orderings before a later removal can erase either move.
        if any(
            old != new and (old.has_prefix(new) or new.has_prefix(old))
            for prior in self.relocations
            for old in (prior.source, prior.destination)
            for new in (move.source, move.destination)
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Cannot move entries into or out of a relocated directory. Use separate edits.",
            )
        projection = {move.source: move.destination}
        self._remap_removals(move.source, move.destination)
        self.created = {path.relocated(projection) for path in self.created}
        self.created_directories = dict.fromkeys(
            path.relocated(projection) for path in self.created_directories
        )
        # Undo can move a restored tree out of a name already vacated by a rename.
        # Its staged entries move, but there is no second physical source.
        if self.origin_of(move.source) is not None:
            self.relocations.append(move)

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
        yield from self.created_directories
        for move in net_relocations(self.relocations):
            yield move.destination

    def _lookup(
        self,
        path: VfsPath,
        *,
        include_aliases: bool,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
    ) -> VfsEntry | None:
        """Resolve a physical path across overlay state and workspace, optionally returning aliases."""
        if path in self.created_directories:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if path in self.created:
            return VfsEntry(path, VfsEntryKind.for_file(path))
        origin, matched_hops = (
            (None, []) if path in self.removed else self._trace_origin(path)
        )
        entry = None
        if origin is not None:
            entry = (
                self.workspace.occupied_entry(origin)
                if include_aliases
                else self.workspace.resolve(origin, on_skipped=on_skipped)
            )
        if entry is not None:
            return _project_via_hops(entry, matched_hops)
        if any(new.has_prefix(path) and new != path for new in self._new_paths()):
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        return None

    def deleted_directories(self) -> tuple[VfsPath, ...]:
        """Retain removed parents needed by final staged children."""
        parents = {
            parent for child in self._new_paths() for parent in child.parent.prefixes()
        }
        return tuple(
            path
            for path in dict.fromkeys(self.removed_directories)
            if path not in parents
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
            if candidate.has_prefix(path) and len(candidate.parts) > len(path.parts)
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
        origin_a = self.origin_of(first)
        origin_b = self.origin_of(second)
        if origin_a is None or origin_b is None:
            return False
        return self.workspace.is_same_entry(origin_a, origin_b)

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
            return decode_utf8_text(self.content)[0]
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

    @cached_property
    def base(self) -> EditWorkspace:
        workspace = self.overlay.workspace
        return workspace.for_projection(self) if self.overlay.changed else workspace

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
        return projected_is_ignored(self.base, self.overlay.resolve_physical(path))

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
