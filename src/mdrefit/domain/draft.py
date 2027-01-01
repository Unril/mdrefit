"""Stage ordered changes to live Markdown documents and physical files."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from operator import attrgetter

from .._compat import freeze
from ..common import MAX_FILE_BYTES
from ..errors import ConflictError, Reason
from .binding import BoundOwner, DraftBindings
from .changes import (
    ChangeSet,
    DerivedKind,
    DraftOutputs,
    FragmentSource,
    PhysicalChange,
    Relocation,
    RemovedFile,
    ReplayMode,
    SubtreeChange,
    TextChange,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    ProseExclusions,
    TextSplice,
    collect_addresses,
)
from .edits import CharOffset, Edit, Edits
from .intents import UpdateContext, UpdateScope
from .ledger import StepChanges
from .paths import VfsPath
from .text import FileTextFormat
from .virtual_overlay import DraftFile, DraftWorkspace, VirtualOverlay
from .workspace import EditWorkspace, LinkPolicy, VfsEntry

__all__ = ["VfsDraft"]


class VfsDraft:
    """Own mutable documents and staged content for one ordered edit."""

    def __init__(self, workspace: EditWorkspace) -> None:
        self.namespace = VirtualOverlay(workspace)
        self._files: dict[VfsPath, DraftFile] = {}
        self.view = DraftWorkspace(self.namespace, self._files)
        self.documents: dict[VfsPath, Document] = {}
        self.step = StepChanges()
        self.bindings = DraftBindings(self.view, self.documents)
        self._created_this_step: set[VfsPath] = set()
        self._step_inputs: dict[VfsPath, DraftFile] = {}
        self._mixed_originals: list[RemovedFile] = []

    def begin_step(self, *, include_ignored_glob: str | None) -> None:
        """Reset step-local ownership and visibility. The overlay version governs ignore caches."""
        self.bindings.begin_step(include_ignored_glob=include_ignored_glob)
        self._step_inputs = self._files.copy()
        self._created_this_step.clear()
        self.step = StepChanges()

    def retry_text_step(
        self, original: Mapping[VfsPath, str], *, include_ignored_glob: str | None
    ) -> None:
        """Restore only the edited operands, keeping the effects of earlier steps."""
        self.documents.update(
            {path: Document.parse(text) for path, text in original.items()}
        )
        self.begin_step(include_ignored_glob=include_ignored_glob)

    @property
    def created_receivers(self) -> tuple[VfsPath, ...]:
        """Retain receiver ownership even when a later step consumes the document."""
        return tuple(
            sorted(self._created_this_step.intersection(self.documents), key=str)
        )

    def step_input_bytes(self, path: VfsPath) -> bytes:
        """Read the pre-step image, including edits and moves from preceding steps."""
        if path in self._step_inputs:
            return self._step_inputs[path].as_bytes(self.namespace.workspace)
        return self.namespace.read_bytes(path)

    def verify_consumed_text(self, path: VfsPath, expected: str) -> None:
        """Guard deleted donors against the version observed at this step's start."""
        if path not in self._step_inputs:
            self.namespace.verify_workspace_text(path, expected)
        elif self._step_inputs[path].as_text() != expected:
            raise ConflictError(Reason.MODIFIED, f"Merge donor changed: {path}")

    def _format_source(self, path: VfsPath) -> VfsPath | None:
        """Follow copies and relocations back to the original workspace file."""
        file = self._files.get(path)
        return (
            file.format_source if file is not None else self.namespace.origin_of(path)
        )

    def record_format_source(
        self, target: VfsPath, donor: VfsPath, *, whole_document: bool = False
    ) -> None:
        """Keep a whole copy byte-exact until a link repair or later edit changes it."""
        content = (
            self.view.read_bytes(donor)
            if whole_document
            else self._files[target].content
        )
        self._files[target] = DraftFile(content, self._format_source(donor))

    def read_physical_bytes(self, physical: VfsPath) -> bytes:
        """Capture a live document during an edit, before its new image is finalized."""
        if physical in self.documents:
            text = self.documents[physical].render()
            if text != self.view.read_text(physical):
                return self.namespace.workspace.encode_text(
                    text, format_source=self._format_source(physical)
                )
        return self.view.read_bytes(physical)

    def physical_entries(
        self,
        root: VfsPath,
        *,
        include_ignored: bool = True,
        links: LinkPolicy = "reject",
    ) -> tuple[VfsEntry, ...]:
        """Collect all overlay entries under root in sorted depth-first order."""
        return tuple(
            self.view.walk_physical(
                root,
                include_ignored=include_ignored,
                links=links,
            )
        )

    def _create_physical_file(self, physical: VfsPath) -> None:
        """Track step ownership separately from the overlay's persistent membership."""
        self.namespace.create_file(physical)
        self._created_this_step.add(physical)

    def create_document(
        self, physical: VfsPath, content: str | Document = ""
    ) -> Document:
        """Mark a physical path created in the overlay and cache its parsed document."""
        self._create_physical_file(physical)
        doc = content if isinstance(content, Document) else Document.parse(content)
        self.documents[physical] = doc
        self._files[physical] = DraftFile("")
        return doc

    def remove_inventory(self, change: PhysicalChange) -> None:
        """Delete a captured tree bottom-up and retain its step-local addresses for undo."""
        for item in change.files:
            self.remove_physical_file(item.path)
        for item in change.files:
            self.namespace.cancel_removed_move(item.path)
        retained: list[VfsPath] = []
        for directory in reversed(change.directories):
            # Implicit parents disappear with their last staged child.
            if self.bindings.resolve_physical(directory) is not None:
                retained.append(directory)
                self.namespace.remove_directory(directory)
            self.namespace.cancel_removed_move(directory)
        self.step.record_change(replace(change, directories=tuple(reversed(retained))))

    def remove_physical_file(self, physical: VfsPath) -> None:
        """Drop any loaded document and mark a physical file removed in the overlay."""
        self.documents.pop(physical, None)
        file = self._files.pop(physical, None)
        # A removal after a rewrite captures only the intermediate LF version.
        if (
            file is not None
            and not self.namespace.is_created(physical)
            and file.format_source is not None
        ):
            raw = self.namespace.workspace.read_bytes(file.format_source)
            if FileTextFormat.detect_newline(raw) == "mixed":
                self._mixed_originals.append(
                    RemovedFile(path=file.format_source, raw=raw)
                )
        self.namespace.remove_file(physical)

    @property
    def mixed_originals(self) -> tuple[RemovedFile, ...]:
        """Original images needed only when another step edited a file before removal."""
        return tuple(self._mixed_originals)

    @property
    def normalized_copies(self) -> tuple[VfsPath, ...]:
        """Only surviving copies with a net rewrite need a conversion warning."""
        return tuple(
            path for path, file in self._files.items() if file.mixed_copy is not None
        )

    def restore_mixed_originals(self, originals: tuple[RemovedFile, ...]) -> None:
        """Use the original bytes only after all earlier edits have been reversed."""
        for original in originals:
            file = self._files.get(original.path)
            restored = DraftFile(original.raw)
            if file is None or file.as_text() != restored.as_text():
                raise ConflictError(
                    Reason.MODIFIED, f"Restored content changed: {original.path}"
                )
            self._files[original.path] = restored

    def restore_physical_file(self, physical: VfsPath, raw: bytes) -> None:
        """Mark a physical file created in the overlay and queue its exact raw bytes."""
        self._create_physical_file(physical)
        self._files[physical] = DraftFile(raw)

    def relocation_inventory(self, source: VfsPath) -> tuple[VfsPath, ...]:
        """Share one pre-move observation between input verification and staging in this step."""
        inventories = self.step.relocation_inventories
        if source not in inventories:
            entries = self.physical_entries(
                source, include_ignored=True, links="reject"
            )
            large = [
                entry.path
                for entry in entries
                if entry.size is not None and entry.size > MAX_FILE_BYTES
            ]
            if large:
                self.step.warn(
                    f"Moving {len(large)} oversized file(s) with metadata-only checks, starting with {large[0]}."
                )
            inventories[source] = tuple(
                sorted((entry.path for entry in entries), key=str)
            )
        return inventories[source]

    def relocate(self, source: VfsPath, destination: VfsPath) -> None:
        """Stage a workspace-relative move, rejecting exact self-addressed moves."""
        source.physical_parts()
        destination.physical_parts()
        if source == destination:
            raise ConflictError(
                Reason.CONSTRAINT, f"Source and destination are identical: {source}"
            )
        if not self.relocation_inventory(source):
            raise ConflictError(Reason.MISSING, "Physical source missing")
        if destination.has_prefix(source):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot relocate a directory into itself"
            )
        self.namespace.vacant_ancestor(destination, source)
        self._apply_relocation(Relocation(source=source, destination=destination))

    @staticmethod
    def _remap_buffer[V](buffer: dict[VfsPath, V], move: Relocation) -> None:
        """Keep staged documents, validation images and origin metadata on the same path."""
        for old in tuple(buffer):
            target = move.apply(old)
            if target != old:
                buffer[target] = buffer.pop(old)

    def _apply_relocation(self, move: Relocation) -> None:
        """Project buffered documents and files into the next step's namespace."""
        self._remap_buffer(self.documents, move)
        self._remap_buffer(self._files, move)
        self._remap_buffer(self._step_inputs, move)
        self.namespace.relocate_entries(move)
        self.step.record_change(move)

    def changes(self) -> ChangeSet:
        """Validate structure and return the finalized logical ChangeSet."""
        changes = self.step.finalize(self.documents)
        exposed = self._validate_structure(
            structural=any(
                isinstance(change, SubtreeChange) for change in changes.write_set
            )
        )
        return replace(changes, exposed_definitions=exposed) if exposed else changes

    def unchanged_origins(self, indexed: set[VfsPath]) -> dict[VfsPath, VfsPath]:
        """Map surviving indexed documents to their inputs for publication guards."""
        return {
            path: origin
            for path in self.documents.keys() - self._files.keys()
            if (origin := self.namespace.origin_of(path)) in indexed
        }

    def outputs(self) -> DraftOutputs:
        """Export validated writes without rendering documents loaded only for inspection."""
        self.namespace.validate_publishable()
        return DraftOutputs(
            documents=freeze(
                {
                    p: f.content
                    for p, f in self._files.items()
                    if isinstance(f.content, str)
                }
            ),
            raw_files=freeze(
                {
                    p: f.content
                    for p, f in self._files.items()
                    if isinstance(f.content, bytes)
                }
            ),
            removed_files=self.namespace.removed_files,
            created_directories=tuple(self.namespace.created_directories),
            removed_directories=self.namespace.deleted_directories(),
            relocations=tuple(self.namespace.relocations),
            cleanup_dirs=tuple(self.namespace.cleaned_directories),
            format_sources=freeze(
                {
                    p: f.format_source
                    for p, f in self._files.items()
                    if f.format_source is not None
                }
            ),
        )

    def addresses(self) -> dict[Owner, VfsPath]:
        """Compute current virtual addresses for every owner across loaded documents."""
        return collect_addresses(self.documents)

    def _validate_structure(
        self, *, structural: bool
    ) -> tuple[tuple[VfsPath, str], ...]:
        """Use each changed document's validated parse as the next step's input."""
        exposed: list[tuple[VfsPath, str]] = []
        for path, doc in self.documents.items():
            rendered = doc.render()
            file = self._files.get(path)
            cached = self.namespace.cached_text_for(path)
            if rendered == (file.as_text() if file else cached):
                continue

            parsed = doc.reparse(rendered)
            prefix = doc.validate_reparse(parsed, structural=structural)
            if prefix:
                owner = collect_addresses({path: doc})[doc.last_body()]
                exposed.append((owner, prefix))
            self.documents[path] = parsed
            if rendered == cached and not self.namespace.is_created(path):
                self._files.pop(path, None)
            elif file is not None:
                self._files[path] = file.rewritten(rendered)
            else:
                self._files[path] = DraftFile(rendered, self._format_source(path))
        return tuple(exposed)

    def restore_definition_owners(self, effects: ChangeSet) -> None:
        """Bind exposed source back to its earlier owner for verification and undo."""
        for path, prefix in effects.exposed_definitions:
            bound = self.bindings.bind_owner(path)
            owner = bound.owner
            doc = bound.document
            if owner is not doc.last_body() or not doc.references.startswith(prefix):
                raise ConflictError(
                    Reason.MODIFIED, "Exposed reference definitions changed"
                )
            owner.body += prefix
            doc.references = doc.references[len(prefix) :]

    def splice_links(
        self,
        splices: Iterable[TextSplice],
        *,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
    ) -> None:
        """Apply bound destinations, refreshing addresses when a heading changes."""
        addresses = self.addresses()
        for owner, fragment, edits in splices:
            owner_path = addresses[owner]
            self.splice(
                owner_path,
                fragment,
                edits,
                owner=owner,
                replay_mode=ReplayMode.EXACT,
                scope=UpdateScope.FILE_LINK,
                context=context,
                derived_kind=derived_kind,
            )
            if fragment == Fragment.HEADING:
                physical = self.bindings.physical_file(owner_path)
                addresses.update(
                    collect_addresses({physical: self.documents[physical]})
                )

    def splice_prose(
        self,
        doc: Document,
        splices: Iterable[TextSplice],
        before: ProseExclusions,
        *,
        context: UpdateContext | None,
    ) -> None:
        """Record independent prose changes against the two complete revisions."""
        pending = [
            (splice, source)
            for splice in splices
            if (source := self._apply_splice(doc, *splice)) is not None
        ]
        addresses = self.addresses()
        after = doc.prose_exclusions()
        for (owner, fragment, edits), source in pending:
            path = addresses[owner]
            self.step.record_change(
                TextChange(
                    owner=path,
                    final_owner=path,
                    fragment=fragment,
                    source=FragmentSource(source),
                    edits=edits,
                    replay_mode=ReplayMode.EXACT
                    if context is not None
                    else ReplayMode.SCOPED,
                    scope=UpdateScope.PROSE,
                    context=context,
                    excluded=before.get((owner, fragment), ()),
                    final_excluded=after.get((owner, fragment), ()),
                )
            )

    def splice(
        self,
        path: VfsPath,
        fragment: Fragment,
        edits: Edits,
        *,
        owner: Owner,
        replay_mode: ReplayMode = ReplayMode.SCOPED,
        scope: UpdateScope | None = None,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
        allow_level_change: bool = False,
    ) -> TextChange | None:
        """Return the recorded edit unless its evidence belongs to a larger change."""
        physical = path if path in self.documents else self.bindings.physical_file(path)
        doc = self.documents[physical]
        source = self._apply_splice(
            doc, owner, fragment, edits, allow_level_change=allow_level_change
        )
        final_owner = path
        if source is not None and fragment == Fragment.HEADING:
            # Sibling ordinals and descendant addresses may change together.
            final_owner = collect_addresses({physical: doc})[owner]
        # A placement captures its final text, including later donor prose and repairs.
        if source is None or self.step.owns_section(owner):
            return None
        if derived_kind is not None and physical in self._created_this_step:
            return None
        change = TextChange(
            owner=path,
            final_owner=final_owner,
            fragment=fragment,
            source=FragmentSource(source),
            edits=tuple(
                edit
                for edit in sorted(edits, key=attrgetter("start", "end"))
                if source[edit.start : edit.end] != edit.text
            ),
            replay_mode=replay_mode,
            scope=scope,
            context=context,
            derived_kind=derived_kind,
        )
        self.step.record_change(change, text_owner=owner)
        return change

    def _apply_splice(
        self,
        doc: Document,
        owner: Owner,
        fragment: Fragment,
        edits: Edits,
        *,
        allow_level_change: bool = False,
    ) -> str | None:
        """Install a checked splice and return the input text if it changed."""
        source = doc.apply_splice(
            owner, fragment, edits, allow_level_change=allow_level_change
        )
        if source is not None:
            self.step.record_splice(owner, fragment, edits)
        return source

    def replace_block(self, bound: BoundOwner, fragment: Fragment, text: str) -> None:
        """Retain exact undo evidence for a document block replacement."""
        original = fragment.read(bound.owner)
        self.splice(
            bound.physical,
            fragment,
            (Edit(start=CharOffset(0), end=CharOffset(len(original)), text=text),),
            owner=bound.owner,
            replay_mode=ReplayMode.EXACT,
        )
