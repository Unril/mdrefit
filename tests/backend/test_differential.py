"""Differential fuzzing comparing mdrefit against a plain-string reference workspace."""

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.storage.filesystem import Snapshot
from tests.backend.support import commit, plan, prepare_undo, publish

_NOTES_CYCLE = ("notes.md", "sub/notes.md", "a/b/notes.md")


def _slug(title: str) -> str:
    return title.lower().replace(" ", "-")


def _normalize_section_gaps(raw: bytes) -> bytes:
    """Normalize single/double LF before H2 headings and trailing EOF newlines."""
    return re.sub(rb"\n\n?(?=## )", b"\n\n", raw.rstrip(b"\n"))


def _rel_href(from_doc: str, to_doc: str) -> str:
    parent = posixpath.dirname(from_doc) or "."
    return posixpath.relpath(to_doc, parent)


@dataclass
class _SimpleSection:
    title: str
    prose: str
    code: str
    link_target: tuple[str, str] | None = None
    link_label: str = "ref"


@dataclass
class _SimpleDoc:
    path: str
    root_title: str
    sections: list[_SimpleSection]

    def render(self) -> str:
        parts = [f"# {self.root_title}"]
        for sec in self.sections:
            lines = [f"## {sec.title}", sec.prose, f"```txt\n{sec.code}\n```"]
            if sec.link_target is not None:
                target_doc, target_title = sec.link_target
                href = _rel_href(self.path, target_doc)
                lines.append(f"See [{sec.link_label}]({href}#{_slug(target_title)}).")
            parts.append("\n\n".join(lines))
        return "\n\n".join(parts) + "\n"


class _SimpleWorkspace:
    """Straightforward string-only reference model with zero Markdown parsing."""

    def __init__(self) -> None:
        self.docs: dict[str, _SimpleDoc] = {
            "guide.md": _SimpleDoc(
                path="guide.md",
                root_title="Guide",
                sections=[
                    _SimpleSection(
                        title="Setup",
                        prose="alpha setup text.",
                        code="alpha code",
                        link_target=("notes.md", "Ref"),
                    ),
                    _SimpleSection(
                        title="Usage",
                        prose="alpha usage text.",
                        code="alpha run",
                    ),
                ],
            ),
            "notes.md": _SimpleDoc(
                path="notes.md",
                root_title="Notes",
                sections=[
                    _SimpleSection(
                        title="Ref",
                        prose="alpha ref text.",
                        code="alpha ref",
                        link_target=("guide.md", "Setup"),
                    ),
                ],
            ),
        }

    def render_files(self) -> dict[PurePosixPath, bytes]:
        return {
            PurePosixPath(path): doc.render().encode("utf-8")
            for path, doc in self.docs.items()
        }

    def notes_key(self) -> str:
        for path in _NOTES_CYCLE:
            if path in self.docs:
                return path
        raise AssertionError("notes document missing from oracle")

    def section_refs(self) -> list[tuple[str, int, _SimpleSection]]:
        return [
            (doc.path, idx, sec)
            for doc in self.docs.values()
            for idx, sec in enumerate(doc.sections)
        ]

    def _rewrite_links(
        self,
        old_target: tuple[str, str],
        new_target: tuple[str, str],
    ) -> None:
        for doc in self.docs.values():
            for sec in doc.sections:
                if sec.link_target == old_target:
                    sec.link_target = new_target

    def update_prose(self, doc_path: str, old: str, new: str) -> None:
        for sec in self.docs[doc_path].sections:
            sec.prose = sec.prose.replace(old, new)
            # UpdateScope.PROSE updates link display text while sparing destinations and code.
            sec.link_label = sec.link_label.replace(old, new)

    def rename_heading(self, doc_path: str, idx: int, new_title: str) -> None:
        sec = self.docs[doc_path].sections[idx]
        old_title = sec.title
        sec.title = new_title
        self._rewrite_links((doc_path, old_title), (doc_path, new_title))

    def insert_section(
        self, doc_path: str, before_idx: int | None, section: _SimpleSection
    ) -> None:
        sections = self.docs[doc_path].sections
        if before_idx is None:
            sections.append(section)
        else:
            sections.insert(before_idx, section)

    def move_section(
        self,
        src_path: str,
        idx: int,
        dst_path: str,
        before_idx: int | None,
    ) -> None:
        sec = self.docs[src_path].sections.pop(idx)
        if src_path == dst_path and before_idx is not None and before_idx > idx:
            before_idx -= 1
        self.insert_section(dst_path, before_idx, sec)
        if src_path != dst_path:
            self._rewrite_links((src_path, sec.title), (dst_path, sec.title))

    def remove_section(self, doc_path: str, idx: int) -> None:
        self.docs[doc_path].sections.pop(idx)

    def relocate_doc(self, old_path: str, new_path: str) -> None:
        doc = self.docs.pop(old_path)
        doc.path = new_path
        self.docs[new_path] = doc
        for current in self.docs.values():
            for sec in current.sections:
                if sec.link_target is not None and sec.link_target[0] == old_path:
                    sec.link_target = (new_path, sec.link_target[1])

    def is_linked(self, doc_path: str, title: str) -> bool:
        target = (doc_path, title)
        return any(
            sec.link_target == target
            for doc in self.docs.values()
            for sec in doc.sections
        )


def _section_vfs_path(doc: _SimpleDoc, title: str) -> VfsPath:
    return (
        VfsPath.parse(doc.path)
        .child(VfsPathPart.heading(doc.root_title, 1))
        .child(VfsPathPart.heading(title, 2))
    )


def _root_vfs_path(doc: _SimpleDoc) -> VfsPath:
    return VfsPath.parse(doc.path).child(VfsPathPart.heading(doc.root_title, 1))


def _assert_matches_oracle(live: Snapshot, oracle: _SimpleWorkspace) -> None:
    expected = oracle.render_files()
    assert set(live.files) == set(expected)
    for path, exp_raw in expected.items():
        actual_raw = live.files[path]
        assert b"\r" not in actual_raw
        assert actual_raw.endswith(b"\n")
        assert b"\n\n\n" not in actual_raw
        assert _normalize_section_gaps(actual_raw) == _normalize_section_gaps(exp_raw)


def test_append_first_sibling_preserves_reciprocal_links_and_undo() -> None:
    oracle = _SimpleWorkspace()
    base = Snapshot(oracle.render_files())
    guide = oracle.docs["guide.md"]
    operation = Move(
        source=_section_vfs_path(guide, "Setup"),
        destination=VfsDestination(_root_vfs_path(guide)),
    )
    pending, _ = plan(base, (operation,), repair_links=True)
    committed, applied = commit(base, pending)
    oracle.move_section("guide.md", 0, "guide.md", None)
    assert [section.title for section in guide.sections] == ["Usage", "Setup"]
    _assert_matches_oracle(applied, oracle)
    assert publish(applied, prepare_undo(committed, applied).inverse) == base


class DifferentialWorkspaceMachine(RuleBasedStateMachine):
    """Compare mdrefit operations on LF lines and content order against a plain-string oracle."""

    def __init__(self) -> None:
        super().__init__()
        self.oracle = _SimpleWorkspace()
        self.live = Snapshot(self.oracle.render_files())
        self._counter = 0

    def _apply(self, op: Operation) -> None:
        pending, _ = plan(self.live, (op,), repair_links=True)
        _, self.live = commit(self.live, pending)

    @rule(use_guide=st.booleans())
    def update_prose(self, use_guide: bool) -> None:
        doc_path = "guide.md" if use_guide else self.oracle.notes_key()
        doc = self.oracle.docs[doc_path]
        token = next(
            (w for sec in doc.sections for w in sec.prose.split() if w.isalpha()),
            None,
        )
        if token is None:
            return
        self._counter += 1
        new_token = f"w{self._counter}"
        self._apply(
            Update(
                target=VfsPath.parse(doc_path),
                scope=UpdateScope.PROSE,
                old=token,
                new=new_token,
            )
        )
        self.oracle.update_prose(doc_path, token, new_token)
        event("diff:update_prose")

    @precondition(lambda self: bool(self.oracle.section_refs()))
    @rule(index=st.integers(min_value=0, max_value=10))
    def rename_heading(self, index: int) -> None:
        refs = self.oracle.section_refs()
        doc_path, sec_idx, sec = refs[index % len(refs)]
        doc = self.oracle.docs[doc_path]
        self._counter += 1
        new_title = f"Topic {self._counter}"
        self._apply(
            Update(
                target=_section_vfs_path(doc, sec.title),
                scope=UpdateScope.HEADING,
                old=sec.title,
                new=new_title,
            )
        )
        self.oracle.rename_heading(doc_path, sec_idx, new_title)
        event("diff:rename_heading")

    @rule(
        use_guide=st.booleans(),
        use_before=st.booleans(),
        before_pick=st.integers(min_value=0, max_value=10),
    )
    def insert_section(
        self, use_guide: bool, use_before: bool, before_pick: int
    ) -> None:
        doc_path = "guide.md" if use_guide else self.oracle.notes_key()
        doc = self.oracle.docs[doc_path]
        self._counter += 1
        sec = _SimpleSection(
            title=f"Added {self._counter}",
            prose=f"alpha added {self._counter}.",
            code=f"alpha snippet {self._counter}",
        )
        before_idx = (
            before_pick % len(doc.sections) if use_before and doc.sections else None
        )
        anchor = (
            VfsPathPart.heading(doc.sections[before_idx].title, 2)
            if before_idx is not None
            else None
        )
        self._apply(
            Insert(
                content=(f"## {sec.title}\n\n{sec.prose}\n\n```txt\n{sec.code}\n```\n"),
                destination=VfsDestination(_root_vfs_path(doc), before=anchor),
            )
        )
        self.oracle.insert_section(doc_path, before_idx, sec)
        event("diff:insert_section")

    @precondition(lambda self: bool(self.oracle.section_refs()))
    @rule(
        src_pick=st.integers(min_value=0, max_value=10),
        dst_is_guide=st.booleans(),
        use_before=st.booleans(),
        before_pick=st.integers(min_value=0, max_value=10),
    )
    def move_section(
        self,
        src_pick: int,
        dst_is_guide: bool,
        use_before: bool,
        before_pick: int,
    ) -> None:
        refs = self.oracle.section_refs()
        src_path, src_idx, sec = refs[src_pick % len(refs)]
        src_doc = self.oracle.docs[src_path]
        dst_path = "guide.md" if dst_is_guide else self.oracle.notes_key()
        dst_doc = self.oracle.docs[dst_path]
        before_idx = (
            before_pick % len(dst_doc.sections)
            if use_before and dst_doc.sections
            else None
        )
        slot = len(dst_doc.sections) if before_idx is None else before_idx
        if src_path == dst_path and slot in (src_idx, src_idx + 1):
            return
        anchor = (
            VfsPathPart.heading(dst_doc.sections[before_idx].title, 2)
            if before_idx is not None
            else None
        )
        self._apply(
            Move(
                source=_section_vfs_path(src_doc, sec.title),
                destination=VfsDestination(_root_vfs_path(dst_doc), before=anchor),
            )
        )
        self.oracle.move_section(src_path, src_idx, dst_path, before_idx)
        event("diff:move_section")

    @precondition(
        lambda self: any(
            len(doc.sections) >= 2
            and any(not self.oracle.is_linked(doc.path, s.title) for s in doc.sections)
            for doc in self.oracle.docs.values()
        )
    )
    @rule(pick=st.integers(min_value=0, max_value=10))
    def remove_section(self, pick: int) -> None:
        candidates = [
            (doc.path, idx, sec)
            for doc in self.oracle.docs.values()
            if len(doc.sections) >= 2
            for idx, sec in enumerate(doc.sections)
            if not self.oracle.is_linked(doc.path, sec.title)
        ]
        doc_path, sec_idx, sec = candidates[pick % len(candidates)]
        doc = self.oracle.docs[doc_path]
        self._apply(Remove(target=_section_vfs_path(doc, sec.title)))
        self.oracle.remove_section(doc_path, sec_idx)
        event("diff:remove_section")

    @rule(dest_idx=st.integers(min_value=0, max_value=len(_NOTES_CYCLE) - 2))
    def relocate_notes(self, dest_idx: int) -> None:
        old_path = self.oracle.notes_key()
        candidates = [path for path in _NOTES_CYCLE if path != old_path]
        new_path = candidates[dest_idx]
        self._apply(
            Move(
                source=VfsPath.parse(old_path),
                destination=VfsDestination(VfsPath.parse(new_path)),
            )
        )
        self.oracle.relocate_doc(old_path, new_path)
        event("diff:relocate_notes")

    @invariant()
    def mdrefit_matches_string_oracle(self) -> None:
        _assert_matches_oracle(self.live, self.oracle)


TestDifferentialWorkspaceMachine = DifferentialWorkspaceMachine.TestCase
