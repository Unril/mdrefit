"""Stateful Hypothesis workspace fuzzing, undo/rollback, and inverse properties."""

import os
import tempfile
from pathlib import Path
from typing import cast

import pytest
from hypothesis import event, given, settings, target
from hypothesis import strategies as st
from hypothesis.extra.hypofuzz import in_hypofuzz_run
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from mdrefit.backend import ApplyStatus, Backend
from mdrefit.domain.documents import Document
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsEntryKind, VfsPath, VfsPathPart
from mdrefit.engine import CommittedTransaction, PendingTransaction, plan
from mdrefit.errors import (
    CommitError,
    ConflictError,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.persistence.codec import decode_record, encode_record
from mdrefit.query import QueryTemplate, VfsQuery, query_vfs
from mdrefit.storage.filesystem import Snapshot, session
from mdrefit.storage.workspace import resolve_workspace_root
from tests.backend.support import commit, publish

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
            Path("guide.md"): _GUIDE_DOC.encode("utf-8"),
            Path("notes.md"): _NOTES_DOC.encode("utf-8"),
        }
    )


def _notes_path(snap: Snapshot) -> Path | None:
    for candidate in (Path("notes.md"), Path("docs/notes.md")):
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


def _pick_prose_token(snap: Snapshot, doc_path: Path) -> str | None:
    raw = snap.files.get(doc_path)
    if raw is None:
        return None
    doc = Document.parse(raw.decode("utf-8"))
    for word in ("alpha", "here", "command", "Details", "body"):
        if any(
            word in sec.body.source for root in doc.children for sec in root.children
        ):
            return word
    return None


def _assert_codec_roundtrip(tx: PendingTransaction | CommittedTransaction) -> None:
    raw_json, blobs = encode_record(tx)
    assert decode_record(raw_json, blobs) == tx


class MarkdownWorkspaceMachine(RuleBasedStateMachine):
    """Drive random edits and undo sequences against an in-memory Markdown workspace."""

    def __init__(self) -> None:
        super().__init__()
        self.live: Snapshot = _seed_snapshot()
        self.history: list[tuple[CommittedTransaction, Snapshot | None]] = []
        self._counter: int = 0
        self._removed_any: bool = False
        self._max_history: int = 0

    def _try_apply(
        self, ops: tuple[Operation, ...], *, marks_removal: bool = False
    ) -> bool:
        before = self.live
        try:
            pending, _ = plan(before, ops, repair_links=True)
        except ConflictError:
            event("rule:conflict")
            return False
        raw_p, blobs_p = encode_record(pending)
        assert decode_record(raw_p, blobs_p) == pending
        committed, after = commit(before, pending)
        _assert_codec_roundtrip(committed)
        committed.verify_applied(after)
        self.history.append((committed, before))
        self.live = after
        if marks_removal:
            self._removed_any = True
        self._max_history = max(self._max_history, len(self.history))
        return True

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule(use_guide=st.booleans())
    def update_prose(self, use_guide: bool) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        doc_path = Path("guide.md") if use_guide else notes
        old_word = _pick_prose_token(self.live, doc_path)
        if old_word is None:
            return
        self._counter += 1
        self._try_apply(
            (
                Update(
                    target=VfsPath.parse(doc_path.as_posix()),
                    scope=UpdateScope.PROSE,
                    old=old_word,
                    new=f"tok{self._counter}",
                ),
            )
        )

    @precondition(lambda self: bool(_h2_sections(self.live)))
    @rule(index=st.integers(min_value=0, max_value=10))
    def rename_heading(self, index: int) -> None:
        sections = _h2_sections(self.live)
        _, sec_path, title = sections[index % len(sections)]
        self._counter += 1
        self._try_apply(
            (
                Update(
                    target=sec_path,
                    scope=UpdateScope.HEADING,
                    old=title,
                    new=f"Topic {self._counter}",
                ),
            )
        )

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule(use_guide=st.booleans())
    def insert_section(self, use_guide: bool) -> None:
        notes = _notes_path(self.live)
        assert notes is not None
        doc_name = "guide.md" if use_guide else notes.as_posix()
        root_heading = "# Guide" if use_guide else "# Notes"
        self._counter += 1
        self._try_apply(
            (
                Insert(
                    content=f"## Added {self._counter}\n\nAlpha body {self._counter}.\n",
                    destination=VfsDestination(
                        VfsPath.parse(f"{doc_name}/{root_heading}")
                    ),
                ),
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
        dest_root = "# Notes" if dest_name == notes.as_posix() else "# Guide"
        self._try_apply(
            (
                Insert(
                    content=sec_path,
                    destination=VfsDestination(
                        VfsPath.parse(f"{dest_name}/{dest_root}")
                    ),
                ),
            )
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
        root_heading = "# Guide" if dest_is_guide else "# Notes"
        self._try_apply(
            (
                Move(
                    source=sec_path,
                    destination=VfsDestination(
                        VfsPath.parse(f"{dest_name}/{root_heading}")
                    ),
                ),
            )
        )

    @precondition(lambda self: _notes_path(self.live) is not None)
    @rule()
    def relocate_notes_file(self) -> None:
        current = _notes_path(self.live)
        assert current is not None
        dest = (
            Path("docs/notes.md") if current == Path("notes.md") else Path("notes.md")
        )
        self._try_apply(
            (
                Move(
                    source=VfsPath.parse(current.as_posix()),
                    destination=VfsDestination(VfsPath.parse(dest.as_posix())),
                ),
            )
        )

    @rule()
    def toggle_frontmatter(self) -> None:
        fm_path = VfsPath.parse("guide.md/@frontmatter.yaml")
        has_fm = self.live.files[Path("guide.md")].startswith(b"---\n")
        if has_fm:
            self._try_apply((Remove(target=fm_path),))
            return
        self._counter += 1
        self._try_apply(
            (
                Insert(
                    content=f"title: Guide\nrev: {self._counter}\n",
                    destination=VfsDestination(fm_path),
                ),
            )
        )

    @precondition(lambda self: len(_h2_sections(self.live)) >= 2)
    @rule(index=st.integers(min_value=0, max_value=10))
    def remove_section(self, index: int) -> None:
        sections = _h2_sections(self.live)
        _, sec_path, _ = sections[index % len(sections)]
        self._try_apply((Remove(target=sec_path),), marks_removal=True)

    @precondition(lambda self: bool(self.history))
    @rule()
    def undo_latest(self) -> None:
        committed, before = self.history[-1]
        if before is None:
            try:
                validated = committed.prepare_undo(self.live)
            except ConflictError, TransactionError:
                event("undo_latest:conflict")
                return
            self.live = publish(self.live, validated.inverse)
            self.history.pop()
            if not self.history:
                self._removed_any = False
            event("undo_latest:ok_diverged")
            return
        validated = committed.prepare_undo(self.live)
        self.live = publish(self.live, validated.inverse)
        self.history.pop()
        if not self.history:
            self._removed_any = False
        event("undo_latest:ok_exact")
        assert self.live.files == before.files

    @precondition(lambda self: len(self.history) >= 2)
    @rule(index=st.integers(min_value=0, max_value=10))
    def undo_earlier(self, index: int) -> None:
        pick = index % (len(self.history) - 1)
        committed, _ = self.history[pick]
        try:
            validated = committed.prepare_undo(self.live)
        except ConflictError, TransactionError:
            event("undo_earlier:conflict")
            return
        self.live = publish(self.live, validated.inverse)
        self.history.pop(pick)
        for idx in range(pick, len(self.history)):
            tx, _ = self.history[idx]
            self.history[idx] = (tx, None)
        event("undo_earlier:ok")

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
        if self._removed_any:
            return
        broken = query_vfs(
            session(self.live), VfsQuery(template=QueryTemplate.BROKEN_LINKS)
        )
        assert broken.items == ()

    @invariant()
    def empty_history_restores_seed_bytes(self) -> None:
        if not self.history:
            assert self.live.files == _seed_snapshot().files

    def teardown(self) -> None:
        target(float(self._max_history), label="history_depth")


TestMarkdownWorkspaceMachine = MarkdownWorkspaceMachine.TestCase


@given(
    steps=st.lists(
        st.sampled_from(("prose", "rename", "insert", "relocate", "frontmatter")),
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
    notes = Path("notes.md")
    last_word = "alpha"
    for idx, step in enumerate(steps, start=1):
        if step == "prose":
            found = _pick_prose_token(live, Path("guide.md"))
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
                destination=VfsDestination(VfsPath.parse("guide.md/# Guide")),
            )
        elif step == "relocate":
            dest = (
                Path("docs/notes.md") if notes == Path("notes.md") else Path("notes.md")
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
                if live.files[Path("guide.md")].startswith(b"---\n")
                else Insert(content=f"rev: {idx}\n", destination=VfsDestination(fm))
            )
        pending, _ = plan(live, (op,), repair_links=True)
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
            destination=VfsDestination(VfsPath.parse("notes.md")),
        )
    elif case == "move_section":
        fwd = Move(
            source=VfsPath.parse("guide.md/# Guide/## Setup"),
            destination=VfsDestination(VfsPath.parse("notes.md/# Notes")),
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
            destination=VfsDestination(VfsPath.parse("guide.md/# Guide")),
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


@pytest.mark.skipif(
    in_hypofuzz_run(), reason="Skip real-disk SQLite I/O during continuous HypoFuzz"
)
@settings(max_examples=15)
@given(
    bom=st.booleans(),
    crlf=st.booleans(),
    fresh_word=_SAFE_TOKEN,
)
def test_real_disk_backend_discard_undo_and_conflict_rollback(
    bom: bool, crlf: bool, fresh_word: str
) -> None:
    """Real Backend discard, undo, and FILE_CHANGED preserve exact raw BOM/EOL bytes."""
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
        prev_env = os.environ.get("MDREFIT_STATE_DIR")
        os.environ["MDREFIT_STATE_DIR"] = str(state_dir)
        try:
            backend = Backend.for_workspace(ws)
            op = Update(
                target=VfsPath.parse("guide.md/# Guide/## Setup"),
                scope=UpdateScope.HEADING,
                old="Setup",
                new=f"Install {fresh_word}",
            )
            # Pending discard leaves disk untouched and clears SQLite row.
            discard_res = backend.prepare(op)
            assert backend.undo(discard_res.edit_id).status is ApplyStatus.DISCARDED
            assert guide_file.read_bytes() == guide_raw
            assert notes_file.read_bytes() == notes_raw
            assert backend.list_records() == ()

            # Apply + undo restores exact raw bytes including BOM and CRLF.
            tx_res = backend.prepare(op)
            assert backend.apply(tx_res.edit_id).status is ApplyStatus.APPLIED
            assert backend.undo(tx_res.edit_id).status is ApplyStatus.UNDONE
            assert guide_file.read_bytes() == guide_raw
            assert notes_file.read_bytes() == notes_raw
            assert backend.list_records() == ()

            # Conflicting external edit rejects apply cleanly with zero partial writes.
            conflict_res = backend.prepare(op)
            edited_raw = guide_raw.replace(b"Setup", b"External")
            guide_file.write_bytes(edited_raw)
            with pytest.raises(TransactionError) as exc:
                backend.apply(conflict_res.edit_id)
            assert exc.value.code is TransactionCode.FILE_CHANGED
            assert guide_file.read_bytes() == edited_raw
            assert notes_file.read_bytes() == notes_raw
        finally:
            if prev_env is None:
                os.environ.pop("MDREFIT_STATE_DIR", None)
            else:
                os.environ["MDREFIT_STATE_DIR"] = prev_env


@pytest.mark.skipif(
    in_hypofuzz_run(),
    reason="Skip real-disk fault injection during continuous HypoFuzz",
)
@settings(max_examples=6)
@given(fail_at=st.sampled_from((1, 2)), fresh_word=_SAFE_TOKEN)
def test_real_disk_partial_publication_rollback_restores_exact_bytes(
    fail_at: int, fresh_word: str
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
        prev_env = os.environ.get("MDREFIT_STATE_DIR")
        os.environ["MDREFIT_STATE_DIR"] = str(state_dir)
        try:
            backend = Backend.for_workspace(ws)
            pending = backend.prepare(
                Update(
                    target=VfsPath.parse("guide.md/# Guide/## Setup"),
                    scope=UpdateScope.HEADING,
                    old="Setup",
                    new=f"Install {fresh_word}",
                )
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
        finally:
            if prev_env is None:
                os.environ.pop("MDREFIT_STATE_DIR", None)
            else:
                os.environ["MDREFIT_STATE_DIR"] = prev_env


def test_query_vfs_depth_limits_are_non_vacuous() -> None:
    """heading_depth=0 returns only physical entries; max_depth=0 stops at root."""
    ws = session(_seed_snapshot())
    flat = query_vfs(ws, VfsQuery(heading_depth=0))
    assert len(flat.items) >= 2
    assert all(isinstance(item, dict) for item in flat.items)
    assert all(
        cast(dict[str, object], item).get("kind") != VfsEntryKind.SECTION.value
        for item in flat.items
    )
    assert query_vfs(ws, VfsQuery(max_depth=0, heading_depth=0)).items == ()
    root_doc = query_vfs(
        ws, VfsQuery(root=VfsPath.parse("guide.md"), max_depth=0, heading_depth=0)
    )
    assert len(root_doc.items) == 1
    depth_one = query_vfs(ws, VfsQuery(max_depth=1, heading_depth=0))
    assert len(depth_one.items) == 2


@given(
    skip=st.integers(min_value=0, max_value=12),
    limit=st.integers(min_value=1, max_value=6),
)
def test_query_vfs_pagination_invariants(skip: int, limit: int) -> None:
    """Pagination slices match the full non-empty query output."""
    ws = session(_seed_snapshot())
    full = query_vfs(ws, VfsQuery(limit=200))
    assert len(full.items) >= 2
    page = query_vfs(ws, VfsQuery(skip=skip, limit=limit))
    expected_slice = full.items[skip : skip + limit]
    assert page.items == expected_slice
    expected_truncated = skip + limit < len(full.items)
    assert page.truncated is expected_truncated
    assert page.next_skip == (skip + limit if expected_truncated else None)


@given(raw=st.text(alphabet="abc/\\\x00~.: ", max_size=25))
def test_resolve_workspace_root_arbitrary_explicit_typed_errors(raw: str) -> None:
    """Arbitrary explicit workspace strings return an existing non-root dir or INVALID_WORKSPACE."""
    resolved: Path | None = None
    error_code: StorageErrorCode | None = None
    try:
        resolved = resolve_workspace_root(explicit=raw)
    except StorageError as exc:
        error_code = exc.code
    if error_code is not None:
        assert error_code is StorageErrorCode.INVALID_WORKSPACE
        return
    assert resolved is not None
    assert resolved.is_dir()
    assert resolved != resolved.parent
