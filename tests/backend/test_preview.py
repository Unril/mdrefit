"""Tests for 5-level DiffMode preview rendering over CommitCandidate."""

from pathlib import Path

import pytest

from mdrefit.domain.changes import (
    ChangeSet,
    DerivedKind,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    RemovedFile,
    SubtreeChange,
    TextChange,
    TextSlice,
    WrapperAction,
    WrapperChange,
)
from mdrefit.domain.documents import Fragment
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.intents import Insert, Move, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath, VfsPathPart
from mdrefit.domain.preview import DiffMode, PreviewOptions, render_preview
from mdrefit.engine import CommitCandidate, plan
from mdrefit.errors import InputErrorCode
from mdrefit.storage.filesystem import (
    UNTRACKED,
    DirectoryAction,
    DirectoryChange,
    FileBatch,
    FileChange,
    FsEntry,
    FsMove,
    Snapshot,
)
from mdrefit.storage.workspace import FileIdentity
from tests.assertions import raises_input


def _text_change(
    owner: str,
    before: str,
    after: str,
    *,
    fragment: Fragment = Fragment.BODY,
    scope: UpdateScope | None = UpdateScope.BODY,
    derived_kind: DerivedKind | None = None,
) -> TextChange:
    """Build a minimal valid TextChange for preview tests."""
    path = VfsPath.parse(owner)
    return TextChange(
        before=TextSlice(
            owner=path,
            fragment=fragment,
            source=before,
            start=CharOffset(0),
            value=before,
        ),
        after=TextSlice(
            owner=path,
            fragment=fragment,
            source=after,
            start=CharOffset(0),
            value=after,
        ),
        scope=scope,
        derived_kind=derived_kind,
    )


def _placed(
    parent: str, heading: str, source: str, right: str | None = None
) -> PlacedSection:
    """Build a PlacedSection anchored under parent with an optional right sibling."""
    part = VfsPathPart(heading)
    right_part = VfsPathPart(right) if right is not None else None
    gap = GapEvidence(parent=VfsPath.parse(parent), left=None, right=right_part)
    return PlacedSection(part=part, source=source, gap=gap)


@pytest.mark.parametrize("mode", list(DiffMode), ids=[m.value for m in DiffMode])
def test_noop_preview_across_all_modes(mode: DiffMode) -> None:
    """No-op candidates report empty diff bodies, zero line stats, and No changes. summary."""
    empty = CommitCandidate(effects=ChangeSet(write_set=()), batch=FileBatch(()))
    rendered = empty.render_preview(PreviewOptions(diff=mode))
    assert rendered.diff == ""
    assert rendered.diff_stats == "+0 -0 lines"
    if mode is DiffMode.STATS:
        assert rendered.summary == ""
    else:
        assert rendered.summary == "No changes."


def test_files_and_ops_modes_summarize_paths_tags_and_ops() -> None:
    """FILES shows compact per-file lines; OPS adds indented logical operation notes."""
    moved_src = _placed("guide.md/# Guide", "## Install", "## Install\n\nRun uv.\n")
    moved_dst = _placed("tutorials/setup.md", "# Install", "# Install\n\nRun uv.\n")
    inserted = _placed("guide.md/# Guide", "## Tips", "## Tips\n\nTip.\n")
    removed = _placed("guide.md/# Guide", "## Legacy", "## Legacy\n\nOld.\n")

    effects = ChangeSet(
        write_set=(
            _text_change(
                "README.md/# Docs",
                "guide.md#install",
                "tutorials/setup.md#install",
                scope=UpdateScope.FILE_LINK,
                derived_kind=DerivedKind.LINK_REPAIR,
            ),
            Relocation(
                source=VfsPath.parse("docs/old.md"),
                destination=VfsPath.parse("docs/new.md"),
            ),
            SubtreeChange(before=moved_src, after=moved_dst),
            SubtreeChange(
                before=GapEvidence(
                    parent=VfsPath.parse("guide.md/# Guide"), left=None, right=None
                ),
                after=inserted,
            ),
            SubtreeChange(
                before=removed,
                after=GapEvidence(
                    parent=VfsPath.parse("guide.md/# Guide"), left=None, right=None
                ),
            ),
            PhysicalChange(
                action=PhysicalAction.REMOVE,
                path=VfsPath.parse("old_dir"),
                is_directory=True,
                files=(RemovedFile(path=VfsPath.parse("old_dir/a.txt"), raw=b"x"),),
            ),
            TextChange(
                before=TextSlice(
                    owner=VfsPath.parse("guide.md/# Guide/## Old"),
                    fragment=Fragment.HEADING,
                    source="## Old\n",
                    start=CharOffset(0),
                    value="## Old\n",
                ),
                after=TextSlice(
                    owner=VfsPath.parse("guide.md/# Guide/## New"),
                    fragment=Fragment.HEADING,
                    source="## New\n",
                    start=CharOffset(0),
                    value="## New\n",
                ),
                scope=UpdateScope.HEADING,
            ),
            WrapperChange(
                document=VfsPath.parse("handbook.md"),
                heading_text="# handbook\n\n",
                action=WrapperAction.CREATE,
            ),
            _text_change("guide.md/# Guide", "alpha", "beta"),
        ),
        warnings=("Dangling link in index.md",),
        replacements=2,
    )
    batch = FileBatch(
        files=(
            FileChange(
                path=Path("tutorials/setup.md"),
                before=None,
                after=b"# Install\n\nRun uv.\n",
            ),
            FileChange(
                path=Path("README.md"),
                before=b"# Docs\n\n[Install](guide.md#install)\n",
                after=b"# Docs\n\n[Install](tutorials/setup.md#install)\n",
            ),
            FileChange(
                path=Path("guide.md"),
                before=b"alpha\n",
                after=b"beta\n",
            ),
        ),
        relocations=(
            FsMove(
                source=Path("docs/old.md"),
                destination=Path("docs/new.md"),
                members=(FsEntry(Path("docs/old.md"), UNTRACKED, False),),
            ),
        ),
        directories=(
            DirectoryChange(path=Path("old_dir"), action=DirectoryAction.REMOVE),
        ),
    )
    candidate = CommitCandidate(effects=effects, batch=batch)

    files_view = candidate.render_preview(PreviewOptions(diff=DiffMode.FILES))
    assert "tutorials/setup.md (+3 -0, new)" in files_view.summary
    assert "README.md (+1 -1, derived)" in files_view.summary
    assert "guide.md (+1 -1)" in files_view.summary
    assert "docs/old.md -> docs/new.md (moved)" in files_view.summary
    assert "old_dir/ (removed dir, 1 file)" in files_view.summary
    assert "replacements: 2" in files_view.summary
    assert "  - " not in files_view.summary
    assert files_view.diff == ""
    assert files_view.diff_stats == "+5 -2 lines"

    ops_view = candidate.render_preview(PreviewOptions(diff=DiffMode.OPS))
    assert (
        "  - move: guide.md/# Guide/## Install -> tutorials/setup.md/# Install"
        in ops_view.summary
    )
    assert "  - insert from move: tutorials/setup.md/# Install" in ops_view.summary
    assert "  - repair links (1)" in ops_view.summary
    assert (
        "  - rename heading: guide.md/# Guide/## Old -> guide.md/# Guide/## New"
        in ops_view.summary
    )
    assert "  - update (1)" in ops_view.summary
    assert ops_view.diff == ""


def test_trimmed_and_full_diff_formats_and_middle_elision() -> None:
    """TRIMMED elides long contiguous runs with +/- prefix; FULL emits git-apply headers."""
    before = "".join(f"old line {i}\n" for i in range(1, 13))
    after = "".join(f"new line {i}\n" for i in range(1, 13))
    candidate = CommitCandidate(
        effects=ChangeSet(write_set=(_text_change("big.md", "old", "new"),)),
        batch=FileBatch(
            (
                FileChange(
                    path=Path("big.md"),
                    before=before.encode(),
                    after=after.encode(),
                ),
            )
        ),
    )

    trimmed = candidate.render_preview(
        PreviewOptions(diff=DiffMode.TRIMMED, max_lines=40)
    )
    assert "-... (6 removed lines omitted) ..." in trimmed.diff
    assert "+... (6 added lines omitted) ..." in trimmed.diff
    assert "--- big.md" in trimmed.diff
    assert "diff --git" not in trimmed.diff
    assert trimmed.diff_stats == "+12 -12 lines"

    full = candidate.render_preview(
        PreviewOptions(diff=DiffMode.FULL, untruncated=True)
    )
    assert "diff --git a/big.md b/big.md" in full.diff
    assert "--- a/big.md" in full.diff
    assert "+++ b/big.md" in full.diff
    assert "-old line 12" in full.diff
    assert "+new line 12" in full.diff
    assert "... (" not in full.diff
    assert full.summary == ""


def test_relocation_and_binary_and_empty_file_diffs() -> None:
    """Relocations, binary files, empty files, and missing EOF newlines render safely."""
    binary = b"\x89PNG\r\n\x1a\n\xff\xfe"
    effects = ChangeSet(
        write_set=(
            Relocation(
                source=VfsPath.parse("a.md"), destination=VfsPath.parse("docs/a.md")
            ),
            PhysicalChange(
                action=PhysicalAction.REMOVE,
                path=VfsPath.parse("img.png"),
                is_directory=False,
            ),
        )
    )
    batch = FileBatch(
        files=(
            FileChange(path=Path("img.png"), before=binary, after=None),
            FileChange(path=Path("empty.md"), before=b"", after=None),
            FileChange(path=Path("blank.md"), before=None, after=b""),
            FileChange(path=Path("noeol.md"), before=b"old", after=b"new"),
            FileChange(
                path=Path("docs/a.md"),
                before=b"See [X](x.md).\n",
                after=b"See [X](../x.md).\n",
            ),
        ),
        relocations=(
            FsMove(
                source=Path("a.md"),
                destination=Path("docs/a.md"),
                members=(FsEntry(Path("a.md"), UNTRACKED, False),),
            ),
        ),
    )
    candidate = CommitCandidate(effects=effects, batch=batch)

    patch = PreviewOptions(diff=DiffMode.FULL, untruncated=True)
    with raises_input(InputErrorCode.INVALID_OPERATION):
        candidate.render_preview(patch)
    text_only = FileBatch(files=batch.files[1:], relocations=batch.relocations)
    full = render_preview(effects, text_only.to_preview(), patch)
    assert "(empty file removed)" not in full.diff
    assert "(empty file created)" not in full.diff
    assert "new file mode 100644" in full.diff
    assert "deleted file mode 100644" in full.diff
    assert "\\ No newline at end of file" in full.diff
    assert "rename from a.md" in full.diff
    assert "rename to docs/a.md" in full.diff

    bounded_full = candidate.render_preview(
        PreviewOptions(diff=DiffMode.FULL, untruncated=False)
    )
    assert "Binary files a/img.png and /dev/null differ" in bounded_full.diff
    assert "(empty file removed)" in bounded_full.diff
    assert "(empty file created)" in bounded_full.diff

    files_view = candidate.render_preview(PreviewOptions(diff=DiffMode.FILES))
    assert f"img.png (deleted, binary, -{len(binary)} B)" in files_view.summary
    assert "a.md -> docs/a.md (+1 -1, moved)" in files_view.summary


@pytest.mark.parametrize(
    ("endpoints", "shown"),
    [
        (("old",), 2),
        (("new",), 2),
        (("old/a.md",), 1),
        (("new/a.md",), 1),
        (("old/a.md", "new/a.md"), 1),
    ],
)
def test_filter_keeps_repaired_links_with_a_move(
    endpoints: tuple[str, ...], shown: int
) -> None:
    """Either endpoint selects the same move, including any content changes."""
    batch = FileBatch(
        files=(
            FileChange(
                path=Path("new/a.md"),
                before=b"[X](x.md)\n",
                after=b"[X](../x.md)\n",
            ),
            FileChange(path=Path("other.md"), before=b"old\n", after=b"new\n"),
        ),
        relocations=(
            FsMove(
                source=Path("old"),
                destination=Path("new"),
                members=(
                    FsEntry(Path("old"), UNTRACKED, True),
                    FsEntry(Path("old/b.md"), UNTRACKED, False),
                    FsEntry(Path("old/a.md"), UNTRACKED, False),
                ),
            ),
        ),
    )
    result = render_preview(
        ChangeSet(write_set=()),
        batch.to_preview(),
        PreviewOptions(diff=DiffMode.FULL, files=tuple(map(VfsPath.parse, endpoints))),
    )
    expected = ["old/a.md -> new/a.md (+1 -1, moved)", "old/b.md -> new/b.md (moved)"]
    assert result.summary.splitlines() == expected[:shown]
    assert result.diff.startswith(
        "diff --git a/old/a.md b/new/a.md\nrename from old/a.md\nrename to new/a.md\n"
    )
    assert result.diff.count("rename from ") == shown
    assert "+[X](../x.md)" in result.diff
    assert "other.md" not in result.diff
    assert result.diff_stats == "+2 -2 lines"
    assert result.filtered_counts == (shown, 3)


def test_file_batch_counts_and_preview_options_validation() -> None:
    """file_change_counts uses single bucket (moved overrides modified); invalid options raise."""
    batch = FileBatch(
        files=(
            FileChange(path=Path("new.md"), before=None, after=b"hi\n"),
            FileChange(path=Path("mod.md"), before=b"a\n", after=b"b\n"),
            FileChange(path=Path("del.md"), before=b"x\n", after=None),
            FileChange(path=Path("sub/moved.md"), before=b"1\n", after=b"2\n"),
        ),
        relocations=(
            FsMove(
                source=Path("dir"),
                destination=Path("sub"),
                members=(
                    FsEntry(Path("dir"), UNTRACKED, True),
                    FsEntry(Path("dir/moved.md"), UNTRACKED, False),
                ),
            ),
        ),
    )
    assert batch.file_change_counts() == (1, 1, 1, 1)

    with raises_input(InputErrorCode.INVALID_OPERATION):
        PreviewOptions(diff=DiffMode.STATS, files=(VfsPath.parse("mod.md"),)).validate()

    with raises_input(InputErrorCode.INVALID_OPERATION):
        PreviewOptions(diff=DiffMode.FILES, max_lines=10).validate()

    with raises_input(InputErrorCode.INVALID_OPERATION):
        PreviewOptions(diff=DiffMode.FULL, max_lines=10, untruncated=True).validate()

    with raises_input(InputErrorCode.INVALID_OPERATION):
        render_preview(
            ChangeSet(write_set=()),
            batch.to_preview(),
            PreviewOptions(diff=DiffMode.FILES, files=(VfsPath.parse("missing.md"),)),
        )


def test_patch_requires_all_files() -> None:
    with raises_input(InputErrorCode.INVALID_OPERATION):
        PreviewOptions(
            diff=DiffMode.FULL, files=(VfsPath.parse("a.md"),), untruncated=True
        ).validate()


def test_patch_refuses_a_file_and_an_explicit_empty_directory() -> None:
    batch = FileBatch(
        files=(FileChange(path=Path("a.md"), before=None, after=b"hi\n"),),
        directories=(
            DirectoryChange(path=Path("empty"), action=DirectoryAction.CREATE),
        ),
    )
    with raises_input(InputErrorCode.INVALID_OPERATION):
        render_preview(
            ChangeSet(write_set=()),
            batch.to_preview(),
            PreviewOptions(diff=DiffMode.FULL, untruncated=True),
        )


def test_empty_directory_move_preserves_both_directory_endpoints() -> None:
    move = FsMove(
        source=Path("old"),
        destination=Path("new"),
        members=(FsEntry(Path("old"), UNTRACKED, True),),
    )
    batch = FileBatch(relocations=(move,)).to_preview()
    effects = ChangeSet(write_set=())
    with raises_input(InputErrorCode.INVALID_OPERATION):
        render_preview(
            effects, batch, PreviewOptions(diff=DiffMode.FULL, untruncated=True)
        )

    result = render_preview(
        effects,
        batch,
        PreviewOptions(diff=DiffMode.FULL, files=(VfsPath.parse("old"),)),
    )
    assert result.summary == "old/ -> new/ (moved)"
    assert result.diff == ""


def test_patch_accepts_directory_move_implied_by_nested_files() -> None:
    move = FsMove(
        source=Path("old"),
        destination=Path("new"),
        members=(
            FsEntry(Path("old"), UNTRACKED, True),
            FsEntry(Path("old/sub"), UNTRACKED, True),
            FsEntry(Path("old/sub/a.md"), UNTRACKED, False),
        ),
    )
    result = render_preview(
        ChangeSet(write_set=()),
        FileBatch(relocations=(move,)).to_preview(),
        PreviewOptions(diff=DiffMode.FULL, untruncated=True),
    )
    assert "rename from old/sub/a.md\nrename to new/sub/a.md\n" in result.diff


def test_line_limits_and_40000_char_ceiling() -> None:
    """Line caps apply cleanly and 40,000-character inline ceiling marks truncation."""
    before = "".join(f"old line {i}\n" for i in range(1, 61))
    after = "".join(f"new line {i}\n" for i in range(1, 61))
    candidate = CommitCandidate(
        effects=ChangeSet(write_set=(_text_change("big.md", "old", "new"),)),
        batch=FileBatch(
            (
                FileChange(
                    path=Path("big.md"),
                    before=before.encode(),
                    after=after.encode(),
                ),
            )
        ),
    )

    capped = candidate.render_preview(PreviewOptions(diff=DiffMode.FULL, max_lines=10))
    assert "... [truncated at 10 lines]" in capped.diff
    assert capped.diff_stats == "+60 -60 lines\nPreview truncated."

    huge_before = ("a" * 25_000) + "\n"
    huge_after = ("b" * 25_000) + "\n"
    huge = CommitCandidate(
        effects=ChangeSet(write_set=(_text_change("wide.md", "a", "b"),)),
        batch=FileBatch(
            (
                FileChange(
                    path=Path("wide.md"),
                    before=huge_before.encode(),
                    after=huge_after.encode(),
                ),
            )
        ),
    )
    rendered = huge.render_preview(PreviewOptions(diff=DiffMode.FULL, max_lines=100))
    assert len(rendered.summary) + len(rendered.diff) <= 40_000
    assert rendered.diff.endswith("... [truncated at 40000 characters]")
    assert "Preview truncated." in rendered.diff_stats


def test_real_engine_extract_and_insert_preview_and_filter() -> None:
    """Real engine extraction/insertion preview accurately and filter by directory prefix."""
    _, candidate = plan(
        Snapshot({Path("g.md"): b"# Guide\n\n## A\n\nBody A.\n\n## B\n\nBody B.\n"}),
        (
            Move(
                source=VfsPath.parse("g.md/# Guide/## B"),
                destination=VfsDestination(VfsPath.parse("sub/b.md")),
            ),
        ),
        repair_links=False,
    )
    ops = candidate.render_preview(PreviewOptions(diff=DiffMode.OPS))
    assert "move: g.md/# Guide/## B -> sub/b.md/# B" in ops.summary
    assert "repair links" not in ops.summary

    filtered = candidate.render_preview(
        PreviewOptions(diff=DiffMode.FILES, files=(VfsPath.parse("sub"),))
    )
    assert "sub/b.md" in filtered.summary
    assert "g.md" not in filtered.summary

    _, insert_cand = plan(
        Snapshot({Path("doc.md"): b"# Guide\n\nNo trailing newline"}),
        (
            Insert(
                content="## Added\n\nBody.\n",
                destination=VfsDestination(VfsPath.parse("doc.md/# Guide")),
            ),
        ),
        repair_links=False,
    )
    insert_full = insert_cand.render_preview(PreviewOptions(diff=DiffMode.FULL))
    assert "+## Added" in insert_full.diff


def test_batch_preview_preserves_cleanup_directories_when_created_dirs_exist() -> None:
    """BatchPreview exposes cleanup directories independently of file writes."""
    batch = FileBatch(
        files=(FileChange(path=Path("index.md"), before=b"old\n", after=b"new\n"),),
        cleanup={Path("empty-dir"): FileIdentity(0, 0)},
    )
    preview = batch.to_preview()
    assert preview.cleanup_directories == (VfsPath.parse("empty-dir"),)


def test_render_preview_truncates_oversized_summary_with_nonempty_diff() -> None:
    """Public render_preview truncates summary > 40,000 chars even when diff text is non-empty."""
    changes = tuple(
        FileChange(
            path=Path(f"docs/section_{i:04d}/" + ("sub_" * 18) + "guide.md"),
            before=b"old\n",
            after=b"new\n",
        )
        for i in range(520)
    )
    preview = FileBatch(files=changes).to_preview()
    result = render_preview(
        ChangeSet(write_set=()),
        preview,
        PreviewOptions(diff=DiffMode.FULL),
    )
    assert len(result.summary) <= 40_000
    assert len(result.summary) + len(result.diff) <= 40_000
    assert result.diff == ""
    assert "truncated at 40000 characters" in result.summary
    assert "Preview truncated." in result.diff_stats


def test_preview_options_rejects_empty_root_filter_and_matches_spaced_filenames() -> (
    None
):
    """R06: root VfsPath() filter is rejected and spaced filenames filter accurately."""
    with raises_input(InputErrorCode.INVALID_OPERATION):
        PreviewOptions(files=(VfsPath(),)).validate()

    spaced = Path("docs/my guide.md")
    other = Path("docs/other.md")
    batch = FileBatch(
        files=(
            FileChange(path=spaced, before=b"old\n", after=b"new\n"),
            FileChange(path=other, before=b"a\n", after=b"b\n"),
        )
    )
    filtered = render_preview(
        ChangeSet(write_set=()),
        batch.to_preview(),
        PreviewOptions(diff=DiffMode.FULL, files=(VfsPath.parse("docs/my guide.md"),)),
    )
    assert "my guide.md" in filtered.diff
    assert "other.md" not in filtered.diff
