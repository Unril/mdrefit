"""Stateful Hypothesis workspace fuzzing, undo/rollback, and inverse properties."""

import os
import tempfile
from dataclasses import replace
from itertools import count
from pathlib import Path, PurePosixPath

import pytest
from hypothesis import assume, event, given, target
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from mdrefit.backend import ApplyStatus, Backend
from mdrefit.domain.documents import Document
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.engine import CommittedTransaction, PendingTransaction
from mdrefit.errors import (
    CommitError,
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
)
from mdrefit.persistence.codec import decode_record, encode_record
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import Snapshot, session
from mdrefit.storage.roots import resolve_cli_workspace
from mdrefit.storage.workspace import FileIdentity
from tests.assertions import raises_transaction
from tests.backend.support import commit, commit_published, plan, prepare, publish

_GUIDE_DOC = (
    "# Guide\n\n"
    "## Setup\n\n"
    "Use alpha here.\n\n"
    "See [Ref](notes.md#ref).\n\n"
    "## Usage\n\n"
    "Run alpha command.\n"
)
_NOTES_DOC = (
    "# Notes\n\n## Ref\n\nDetails about alpha.\n\nBack to [Setup](guide.md#setup).\n"
)
_SAFE_TOKEN = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8)


def _seed_snapshot() -> Snapshot:
    return Snapshot(
        {
            PurePosixPath("guide.md"): _GUIDE_DOC.encode("utf-8"),
            PurePosixPath("notes.md"): _NOTES_DOC.encode("utf-8"),
        }
    )


def _notes_path(snap: Snapshot) -> PurePosixPath | None:
    for candidate in (PurePosixPath("notes.md"), PurePosixPath("docs/notes.md")):
        if candidate in snap.files:
            return candidate
    return None


def _h2_sections(snap: Snapshot) -> list[tuple[str, VfsPath, str]]:
    found: list[tuple[str, VfsPath, str]] = []
    for path, raw in sorted(snap.files.items()):
        if path.suffix != ".md":
            continue
        doc = Document.parse(raw.decode("utf-8"))
        for root_sec in doc.children:
            for child in root_sec.children:
                sec_path = (
                    VfsPath.parse(path.as_posix())
                    .child(VfsPathPart.heading(root_sec.heading.title, 1))
                    .child(VfsPathPart.heading(child.heading.title, 2))
                )
                found.append((path.as_posix(), sec_path, child.heading.title))
    return found


def _section_destination(document: str) -> VfsDestination:
    heading = "# Guide" if document == "guide.md" else "# Notes"
    return VfsDestination(VfsPath.parse(f"{document}/{heading}"))


def _pick_prose_token(snap: Snapshot, doc_path: PurePosixPath) -> str | None:
    raw = snap.files.get(doc_path)
    if raw is None:
        return None
    doc = Document.parse(raw.decode("utf-8"))
    for word in ("alpha", "here", "command", "Details", "body"):
        if any(word in sec.body for root in doc.children for sec in root.children):
            return word
    return None


def _assert_codec_roundtrip(tx: PendingTransaction | CommittedTransaction) -> None:
    raw_json, blobs = encode_record(tx)
    assert decode_record(raw_json, blobs) == tx


class MarkdownWorkspaceMachine(RuleBasedStateMachine):
    """Drive random edits and undo sequences against an in-memory Markdown workspace."""

    def __init__(self) -> None:
        super().__init__()
        self._inodes = count(1)
        seed = _seed_snapshot()
        self.live = replace(
            seed,
            identities={
                path: FileIdentity(1, next(self._inodes)) for path in seed.files
            },
        )
        self.history: list[tuple[CommittedTransaction, Snapshot | None]] = []
        self._counter: int = 0
        self._max_history: int = 0

    def _apply(self, operation: Operation, *, may_conflict: bool = False) -> None:
        before = self.live
        try:
            pending, _ = plan(before, (operation,))
        except ConflictError:
            if not may_conflict:
                raise
            event("rule:conflict")
            return
        _assert_codec_roundtrip(pending)
        validated = pending.revalidate(before)
        after = publish(before, validated.candidate, inodes=self._inodes)
        committed = commit_published(validated, after)
        _assert_codec_roundtrip(committed)
        committed.verify_applied(after)
        self.history.append((committed, before))
        self.live = after
        self._max_history = max(self._max_history, len(self.history))

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule(use_guide=st.booleans())
    def update_prose(self, use_guide: bool) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        doc_path = PurePosixPath("guide.md") if use_guide else notes
        old_word = _pick_prose_token(self.live, doc_path)
        if old_word is None:
            return
        self._counter += 1
        self._apply(
            Update(
                target=VfsPath.parse(doc_path.as_posix()),
                scope=UpdateScope.PROSE,
                old=old_word,
                new=f"tok{self._counter}",
            )
        )

    @precondition(lambda self: bool(_h2_sections(self.live)))
    @rule(index=st.integers(min_value=0, max_value=10))
    def rename_heading(self, index: int) -> None:
        sections = _h2_sections(self.live)
        _, sec_path, title = sections[index % len(sections)]
        self._counter += 1
        self._apply(
            Update(
                target=sec_path,
                scope=UpdateScope.HEADING,
                old=title,
                new=f"Topic {self._counter}",
            ),
            may_conflict=True,
        )

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule(use_guide=st.booleans())
    def insert_section(self, use_guide: bool) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        doc_name = "guide.md" if use_guide else notes.as_posix()
        self._counter += 1
        self._apply(
            Insert(
                content=f"## Added {self._counter}\n\nAlpha body {self._counter}.\n",
                destination=_section_destination(doc_name),
            )
        )

    @precondition(
        lambda self: (
            len(_h2_sections(self.live)) >= 1 and _notes_path(self.live) is not None
        )
    )
    @rule(src_index=st.integers(min_value=0, max_value=10))
    def copy_section(self, src_index: int) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        sections = _h2_sections(self.live)
        src_doc, sec_path, _ = sections[src_index % len(sections)]
        dest_name = notes.as_posix() if src_doc == "guide.md" else "guide.md"
        destination = _section_destination(dest_name)
        self._apply(
            Insert(content=sec_path, destination=destination), may_conflict=True
        )

    @precondition(
        lambda self: (
            len(_h2_sections(self.live)) >= 2 and _notes_path(self.live) is not None
        )
    )
    @rule(
        src_index=st.integers(min_value=0, max_value=10),
        dest_is_guide=st.booleans(),
    )
    def move_section(self, src_index: int, dest_is_guide: bool) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        sections = _h2_sections(self.live)
        src_doc, sec_path, _ = sections[src_index % len(sections)]
        dest_name = "guide.md" if dest_is_guide else notes.as_posix()
        if src_doc == dest_name:
            return
        destination = _section_destination(dest_name)
        self._apply(Move(source=sec_path, destination=destination), may_conflict=True)

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule()
    def relocate_notes_file(self) -> None:
        current = _notes_path(self.live)
        assert current is not None
        dest = (
            PurePosixPath("docs/notes.md")
            if current == PurePosixPath("notes.md")
            else PurePosixPath("notes.md")
        )
        self._apply(
            Move(
                source=VfsPath.parse(current.as_posix()),
                destination=VfsDestination(VfsPath.parse(dest.as_posix())),
            )
        )

    @rule()
    def toggle_frontmatter(self) -> None:
        fm_path = VfsPath.parse("guide.md/@frontmatter.yaml")
        has_fm = self.live.files[PurePosixPath("guide.md")].startswith(b"---\n")
        if has_fm:
            self._apply(Remove(target=fm_path))
            return
        self._counter += 1
        self._apply(
            Insert(
                content=f"title: Guide\nrev: {self._counter}\n",
                destination=VfsDestination(fm_path),
            )
        )

    @precondition(lambda self: len(_h2_sections(self.live)) >= 2)
    @rule(index=st.integers(min_value=0, max_value=10))
    def remove_section(self, index: int) -> None:
        sections = _h2_sections(self.live)
        _, sec_path, _ = sections[index % len(sections)]
        self._apply(Remove(target=sec_path), may_conflict=True)

    def _undo(self, index: int) -> Reason | None:
        """Return a refusal reason only when another edit could have changed the target."""
        committed, before = self.history[index]
        latest = index == len(self.history) - 1
        try:
            validated = committed.prepare_undo(self.live)
        except ConflictError as err:
            if latest and before is not None:
                raise
            return err.reason
        self.live = publish(self.live, validated.inverse, inodes=self._inodes)
        self.history.pop(index)
        if latest and before is not None:
            assert self.live.files == before.files
            assert self.live.directories == before.directories
        for idx in range(index, len(self.history)):
            tx, _ = self.history[idx]
            self.history[idx] = (tx, None)
        return None

    @precondition(lambda self: bool(self.history))
    @rule()
    def undo_latest(self) -> None:
        exact = self.history[-1][1] is not None
        if self._undo(len(self.history) - 1) is None:
            event("undo_latest:ok_exact" if exact else "undo_latest:ok_diverged")
        else:
            event("undo_latest:conflict")

    @precondition(lambda self: len(self.history) >= 2)
    @rule(data=st.data())
    def undo_earlier(self, data: st.DataObject) -> None:
        index = data.draw(st.integers(0, len(self.history) - 2))
        reason = self._undo(index)
        event("undo_earlier:ok" if reason is None else "undo_earlier:conflict")

    @invariant()
    def all_markdown_remains_valid_and_lossless(self) -> None:
        for path, raw in self.live.files.items():
            if path.suffix != ".md":
                continue
            text = raw.decode("utf-8")
            assert "\r" not in text
            assert Document.parse(text).render() == text

    @invariant()
    def live_links_stay_valid_without_removals(self) -> None:
        operations = (
            item.step.operation for tx, _ in self.history for item in tx.steps
        )
        if any(
            isinstance(op, Remove) and not op.target.is_metadata for op in operations
        ):
            return
        broken = query_vfs(
            session(self.live).workspace, VfsQuery(select=".audit.broken[]")
        )
        assert broken.items == ()

    @invariant()
    def empty_history_restores_seed_bytes(self) -> None:
        if not self.history:
            seed = _seed_snapshot()
            assert self.live.files == seed.files
            assert self.live.directories == seed.directories

    def teardown(self) -> None:
        target(float(self._max_history), label="history_depth")
        while self.history:
            blocked: set[Reason] = set()
            for index in reversed(range(len(self.history))):
                reason = self._undo(index)
                if reason is None:
                    self.live_links_stay_valid_without_removals()
                    break
                blocked.add(reason)
            else:
                # Out-of-order undo can remove a placement anchor or make a heading ambiguous.
                event(f"cleanup:blocked ({', '.join(sorted(blocked))})")
                self.all_markdown_remains_valid_and_lossless()
                return
        event("cleanup:restored")
        self.empty_history_restores_seed_bytes()


TestMarkdownWorkspaceMachine = MarkdownWorkspaceMachine.TestCase


# Each site keeps its immediate neighbors, even when two share a paragraph.
_PROSE_SITES = [
    ("README.md", "connected notes"),
    ("README.md", "organizes"),
    ("README.md", "clear subject"),
    ("docs/guide.md", "explore Project"),
    ("docs/guide.md", "groups pages"),
    ("docs/guide.md", "sequence of actions"),
    ("docs/guide.md", "term is unfamiliar"),
    ("docs/setup.md", "installation command"),
    ("docs/operations.md", "normal update"),
    ("docs/operations.md", "April review"),
]


@given(
    sites=st.lists(st.sampled_from(_PROSE_SITES), min_size=3, max_size=10, unique=True),
    data=st.data(),
)
def test_independent_updates_survive_shuffled_undo(
    atlas_snapshot: Snapshot, sites: list[tuple[str, str]], data: st.DataObject
) -> None:
    """Every intermediate workspace must contain exactly the still-active replacements."""
    live = atlas_snapshot
    active: dict[int, CommittedTransaction] = {}

    def check_workspace() -> None:
        expected = dict(atlas_snapshot.files)
        for i in active:
            name, word = sites[i]
            path = PurePosixPath(name)
            expected[path] = expected[path].replace(
                word.encode(), f"token-{i}".encode()
            )
        assert live.files == expected
        assert live.directories == atlas_snapshot.directories

    for i, (name, word) in enumerate(sites):
        update = Update(
            target=VfsPath.parse(name),
            scope=UpdateScope.PROSE,
            old=word,
            new=f"token-{i}",
        )
        pending, _ = plan(live, (update,))
        active[i], live = commit(live, pending)
        check_workspace()

    for i in data.draw(st.permutations(list(active)), label="undo order"):
        inverse = active.pop(i).prepare_undo(live).inverse
        live = publish(live, inverse)
        check_workspace()


@given(
    steps=st.lists(
        st.sampled_from(
            ("prose", "rename", "insert", "relocate", "archive", "frontmatter")
        ),
        min_size=1,
        max_size=5,
    )
)
def test_random_edit_sequence_apply_then_undo_all_restores_exact_state(
    steps: list[str],
) -> None:
    """Any sequence of valid edits applied sequentially restores exact bytes on LIFO undo."""
    live = _seed_snapshot()
    initial = live
    stack: list[CommittedTransaction] = []
    notes = PurePosixPath("notes.md")
    last_word = "alpha"
    for idx, step in enumerate(steps, start=1):
        extra: tuple[Operation, ...] = ()
        if step == "prose":
            found = _pick_prose_token(live, PurePosixPath("guide.md"))
            word = found if found is not None else last_word
            next_word = f"rep{idx}"
            op: Operation = Update(
                target=VfsPath.parse("guide.md"),
                scope=UpdateScope.PROSE,
                old=word,
                new=next_word,
            )
            last_word = next_word
        elif step == "rename":
            secs = _h2_sections(live)
            _, sec_path, title = secs[0]
            op = Update(
                target=sec_path,
                scope=UpdateScope.HEADING,
                old=title,
                new=f"Renamed {idx}",
            )
        elif step == "insert":
            op = Insert(
                content=f"## Extra {idx}\n\nBody {idx}.\n",
                destination=VfsDestination.parse("guide.md/# Guide"),
            )
        elif step == "archive":
            source = VfsPath.parse(notes.as_posix())
            op = Move(
                source=source,
                destination=VfsDestination(VfsPath.parse(f"archive-{idx}.md")),
            )
            extra = (
                Insert(content=f"# Notes {idx}\n", destination=VfsDestination(source)),
            )
        elif step == "relocate":
            dest = (
                PurePosixPath("docs/notes.md")
                if notes == PurePosixPath("notes.md")
                else PurePosixPath("notes.md")
            )
            op = Move(
                source=VfsPath.parse(notes.as_posix()),
                destination=VfsDestination(VfsPath.parse(dest.as_posix())),
            )
            notes = dest
        else:
            fm = VfsPath.parse("guide.md/@frontmatter.yaml")
            op = (
                Remove(target=fm)
                if live.files[PurePosixPath("guide.md")].startswith(b"---\n")
                else Insert(content=f"rev: {idx}\n", destination=VfsDestination(fm))
            )
        pending, _ = plan(live, (op, *extra), repair_links=True)
        committed, live = commit(live, pending)
        committed.verify_applied(live)
        stack.append(committed)

    for tx in reversed(stack):
        live = publish(live, tx.prepare_undo(live).inverse)
    assert live.files == initial.files
    assert live.directories == initial.directories


@given(
    case=st.sampled_from(
        ("rename", "relocate", "move_section", "prose", "insert_remove", "frontmatter")
    ),
    fresh_word=_SAFE_TOKEN,
)
def test_algebraic_forward_inverse_operations_restore_exact_state(
    case: str, fresh_word: str
) -> None:
    """Applying op then a fresh forward reverse_op (not undo) restores exact bytes."""
    base = _seed_snapshot()
    if case == "rename":
        new_title = f"Title {fresh_word}"
        fwd: Operation = Update(
            target=VfsPath.parse("guide.md/# Guide/## Setup"),
            scope=UpdateScope.HEADING,
            old="Setup",
            new=new_title,
        )
        inv: Operation = Update(
            target=VfsPath.parse(f"guide.md/# Guide/## {new_title}"),
            scope=UpdateScope.HEADING,
            old=new_title,
            new="Setup",
        )
    elif case == "relocate":
        dest = f"dir/{fresh_word}/notes.md"
        fwd = Move(
            source=VfsPath.parse("notes.md"),
            destination=VfsDestination(VfsPath.parse(dest)),
        )
        inv = Move(
            source=VfsPath.parse(dest),
            destination=VfsDestination.parse("notes.md"),
        )
    elif case == "move_section":
        fwd = Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination.parse("notes.md/# Notes"),
        )
        inv = Move(
            source=VfsPath.parse("notes.md/# Notes/## Setup"),
            destination=VfsDestination(
                VfsPath.parse("guide.md/# Guide"),
                before=VfsPathPart.heading("Usage", 2),
            ),
        )
    elif case == "prose":
        replacement = f"zz{fresh_word}zz"
        fwd = Update(
            target=VfsPath.parse("guide.md"),
            scope=UpdateScope.PROSE,
            old="alpha",
            new=replacement,
        )
        inv = Update(
            target=VfsPath.parse("guide.md"),
            scope=UpdateScope.PROSE,
            old=replacement,
            new="alpha",
        )
    elif case == "insert_remove":
        sec_title = f"Extra {fresh_word}"
        fwd = Insert(
            content=f"## {sec_title}\n\nTemp.\n",
            destination=VfsDestination.parse("guide.md/# Guide"),
        )
        inv = Remove(target=VfsPath.parse(f"guide.md/# Guide/## {sec_title}"))
    else:
        fmt_name = "@frontmatter.yaml"
        fwd = Insert(
            content=f"tag: {fresh_word}\n",
            destination=VfsDestination(VfsPath.parse(f"guide.md/{fmt_name}")),
        )
        inv = Remove(target=VfsPath.parse(f"guide.md/{fmt_name}"))

    p1, _ = plan(base, (fwd,), repair_links=True)
    _, mid = commit(base, p1)
    p2, _ = plan(mid, (inv,), repair_links=True)
    _, final = commit(mid, p2)
    assert final.files == base.files


@pytest.mark.parametrize("bom", [False, True])
@pytest.mark.parametrize("crlf", [False, True])
def test_real_disk_backend_undo_reapply_and_conflict_rollback(
    *, bom: bool, crlf: bool
) -> None:
    """Undo and refused reapplication preserve exact BOM and line endings."""
    eol = "\r\n" if crlf else "\n"
    prefix = b"\xef\xbb\xbf" if bom else b""
    guide_raw = prefix + _GUIDE_DOC.replace("\n", eol).encode("utf-8")
    notes_raw = prefix + _NOTES_DOC.replace("\n", eol).encode("utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ws = root / "ws"
        ws.mkdir()
        state_dir = root / "state"
        guide_file = ws / "guide.md"
        notes_file = ws / "notes.md"
        guide_file.write_bytes(guide_raw)
        notes_file.write_bytes(notes_raw)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("MDREFIT_STATE_DIR", str(state_dir))
            backend = Backend.for_workspace(ws)
            op = Update(
                target=VfsPath.parse("guide.md/# Guide/## Setup"),
                scope=UpdateScope.HEADING,
                old="Setup",
                new="Install guide",
            )
            edit_id = prepare(backend, op).edit_id
            assert backend.undo(edit_id).status is ApplyStatus.UNDONE
            assert guide_file.read_bytes() == guide_raw
            assert notes_file.read_bytes() == notes_raw

            assert backend.apply(edit_id).status is ApplyStatus.APPLIED
            assert backend.undo(edit_id).status is ApplyStatus.UNDONE
            assert guide_file.read_bytes() == guide_raw
            assert notes_file.read_bytes() == notes_raw

            edited_raw = guide_raw.replace(b"Setup", b"External")
            guide_file.write_bytes(edited_raw)
            with raises_transaction(TransactionCode.FILE_CHANGED):
                backend.apply(edit_id)
            assert guide_file.read_bytes() == edited_raw
            assert notes_file.read_bytes() == notes_raw


@pytest.mark.parametrize("fail_at", [1, 2])
def test_real_disk_partial_publication_rollback_restores_exact_bytes(
    fail_at: int,
) -> None:
    """Mid-publication OSError rolls back every replaced file to exact pre-apply bytes."""
    real_replace = os.replace
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ws = root / "ws"
        ws.mkdir()
        state_dir = root / "state"
        files = {
            "guide.md": b"# Guide\n\n## Setup\n\nSteps.\n",
            "a.md": b"# A\n\nSee [Setup](guide.md#setup).\n",
            "b.md": b"# B\n\nAlso [Setup](guide.md#setup).\n",
        }
        for name, content in files.items():
            (ws / name).write_bytes(content)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("MDREFIT_STATE_DIR", str(state_dir))
            backend = Backend.for_workspace(ws)
            pending = prepare(
                backend,
                Update(
                    target=VfsPath.parse("guide.md/# Guide/## Setup"),
                    scope=UpdateScope.HEADING,
                    old="Setup",
                    new="Install guide",
                ),
            )
            calls = 0

            def failing_replace(
                src: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                dst: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                *,
                src_dir_fd: int | None = None,
                dst_dir_fd: int | None = None,
            ) -> None:
                nonlocal calls
                if Path(os.fsdecode(dst)).resolve().is_relative_to(ws.resolve()):
                    calls += 1
                    if calls == fail_at:
                        raise OSError("injected publication fault")
                real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(os, "replace", failing_replace)
                with pytest.raises(CommitError) as exc:
                    backend.apply(pending.edit_id)
            assert exc.value.code is TransactionCode.WRITE_FAILED
            for name, original_raw in files.items():
                assert (ws / name).read_bytes() == original_raw


def test_query_vfs_pagination_invariants() -> None:
    """Pagination slices match the full non-empty query output."""
    ws = session(_seed_snapshot()).workspace
    paths = "traverse | .path"
    full = query_vfs(ws, VfsQuery(select=paths, limit=200))
    assert len(full.items) == 8

    @given(skip=st.integers(0, 12), limit=st.integers(1, 6))
    def check_page(skip: int, limit: int) -> None:
        page = query_vfs(ws, VfsQuery(select=paths, skip=skip, limit=limit))
        expected_slice = full.items[skip : skip + limit]
        assert page.items == expected_slice
        expected_truncated = skip + limit < len(full.items)
        assert page.truncated is expected_truncated
        assert page.next_skip == (skip + limit if expected_truncated else None)

    check_page()


@given(raw=st.text(alphabet="abc/\\\x00~.: ", max_size=25))
def test_arbitrary_explicit_workspace_typed_errors(raw: str) -> None:
    """Local workspace strings return an existing non-root dir or INVALID_WORKSPACE."""
    # Keep network shares, drive-relative paths and named homes out of OS lookups.
    assume(not raw.startswith(("/", "\\")) and ":" not in raw)
    assume(not raw.startswith("~") or raw[1:2] in ("", "/", "\\"))
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp)
        patch.setenv("HOME", tmp)
        patch.setenv("USERPROFILE", tmp)
        try:
            resolved = resolve_cli_workspace(raw).root
        except StorageError as exc:
            code = exc.code
        else:
            assert resolved.is_dir()
            assert resolved != resolved.parent
            return
        assert code is StorageErrorCode.INVALID_WORKSPACE
