"""Opt-in backend benchmarks with deterministic Markdown and real file edits."""

from collections.abc import Callable
from pathlib import Path

import pytest
from pytest_benchmark.fixture import BenchmarkFixture

from mdrefit.backend import Backend
from mdrefit.domain.intents import Insert, Move, Update, UpdateScope
from mdrefit.domain.link_checks import resolve_local_path
from mdrefit.domain.links import scan_links
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem
from tests.backend.support import prepare


def _document(prefix: str, sections: int) -> bytes:
    """Build deterministic sections with lists, fenced examples, and nested headings."""
    blocks = [
        f"## {prefix} {i}\n\n"
        f"Description of {prefix} {i}.\n\n"
        "- First item\n- Second item\n\n"
        "```md\n# Example heading\n```\n\n"
        f"### Details\n\nDetails for {prefix} {i}.\n"
        for i in range(sections)
    ]
    return ("# Guide\n\n" + "\n".join(blocks)).encode()


def _measure(benchmark: BenchmarkFixture, workflow: Callable[[], None]) -> None:
    """Measure five rounds after one warm-up using the same workflow assertions."""
    # pytest-benchmark does not annotate its callable parameters.
    benchmark.pedantic(workflow, rounds=5, warmup_rounds=1)  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.parametrize(
    ("folders", "patterns"), [(2, 0), (20, 300)], ids=["small", "large"]
)
def test_ignore_scan(
    benchmark: BenchmarkFixture, tmp_path: Path, folders: int, patterns: int
) -> None:
    rules = "build/\n*.draft.md\n!keep.draft.md\n"
    rules += "".join(f"generated-{i}/**\n" for i in range(patterns))
    (tmp_path / ".gitignore").write_text(rules, encoding="utf-8")
    for folder in ["build", *(f"docs-{n}" for n in range(folders))]:
        base = tmp_path / folder
        base.mkdir()
        (base / ".gitignore").write_bytes(b"private*.md\n")
        for i in range(100):
            (base / f"topic-{i}.md").touch()
        for name in ("private.md", "omit.draft.md", "keep.draft.md"):
            (base / name).touch()

    query = VfsQuery(select="walk_fs | documents | .path")

    def scan() -> None:
        fs = FileSystem(tmp_path).workspace
        paths = query_vfs(fs, query).items
        assert len(paths) == folders * 101
        assert "docs-0/keep.draft.md" in paths
        assert "docs-0/omit.draft.md" not in paths
        assert "docs-0/private.md" not in paths
        assert "build/topic-0.md" not in paths

    _measure(benchmark, scan)


@pytest.mark.parametrize("count", [800, 1600])
@pytest.mark.parametrize("suffix", ["", "guide.md)"], ids=["open", "inner-link"])
def test_unclosed_link_destinations(
    benchmark: BenchmarkFixture, count: int, suffix: str
) -> None:
    text = "[x](" * count + suffix

    doc = VfsPath.parse("guide.md")

    def scan() -> None:
        resolved = [
            target[0]
            for link in scan_links(text)
            if (target := resolve_local_path(link, doc)) is not None
        ]
        assert resolved == (["guide.md"] if suffix else [])

    _measure(benchmark, scan)


def test_titled_links(benchmark: BenchmarkFixture) -> None:
    """Scan one paragraph with many protected titles and one ordinary link."""
    text = '[a](b.md "[example](skip.md)") ' * 2000 + "[real](guide.md)"

    doc = VfsPath.parse("guide.md")

    def scan() -> None:
        targets = [
            target[0]
            for link in scan_links(text)
            if (target := resolve_local_path(link, doc)) is not None
        ]
        assert len(targets) == 2001
        assert targets[-1] == "guide.md"
        assert all(target == "b.md" for target in targets[:-1])

    _measure(benchmark, scan)


@pytest.mark.parametrize("sections", [100, 500])
def test_outline(benchmark: BenchmarkFixture, tmp_path: Path, sections: int) -> None:
    root = tmp_path.resolve()
    (root / "guide.md").write_bytes(_document("Section", sections))
    query = VfsQuery(
        select='walk_nodes | sections | .path + "  L" + (.line | tostring)'
    )

    def workflow() -> None:
        fs = FileSystem(root).workspace
        page = query_vfs(fs, query, root=VfsPath.parse("guide.md"))
        assert len(page.items) == 1 + 2 * sections
        assert page.items[0] == "guide.md/# Guide  L1"
        last = page.items[-1]
        assert isinstance(last, str)
        assert last.startswith(
            f"guide.md/# Guide/## Section {sections - 1}/### Details  L"
        )

    _measure(benchmark, workflow)


@pytest.mark.parametrize("sections", [100, 500])
def test_update_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, sections: int
) -> None:
    root = tmp_path.resolve()
    path = root / "guide.md"
    original = _document("Section", sections)
    path.write_bytes(original)
    target = sections // 2
    expected = original.replace(
        f"Description of Section {target}.".encode(), b"Updated description."
    )
    op = Update(
        target=VfsPath.parse(f"guide.md/# Guide/## Section {target}"),
        scope=UpdateScope.BODY,
        new=(
            "\nUpdated description.\n\n"
            "- First item\n- Second item\n\n"
            "```md\n# Example heading\n```\n\n"
        ),
    )
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        preview = prepare(backend, op, select=".changes[].diff")
        assert "Updated description." in str(preview.items)
        backend.apply(preview.edit_id)
        assert path.read_bytes() == expected
        backend.undo(preview.edit_id)
        assert path.read_bytes() == original

    _measure(benchmark, workflow)


def test_copy_and_move_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    source, destination = root / "source.md", root / "destination.md"
    src_original = _document("Source", 300)
    dst_original = _document("Destination", 300)
    source.write_bytes(src_original)
    destination.write_bytes(dst_original)

    src_section = VfsPath.parse("source.md/# Guide/## Source 150")
    before_part = VfsPath.parse("destination.md/# Guide/## Destination 150").parts[-1]
    target_dest = VfsDestination(
        path=VfsPath.parse("destination.md/# Guide"), before=before_part
    )
    copy_op = Insert(content=src_section, destination=target_dest)
    move_op = Move(source=src_section, destination=target_dest)
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        copied = prepare(backend, copy_op, select=".changes[].diff")
        backend.apply(copied.edit_id)
        assert source.read_bytes() == src_original
        copied_bytes = destination.read_bytes()
        assert copied_bytes.index(b"## Source 150\n") < copied_bytes.index(
            b"## Destination 150\n"
        )
        backend.undo(copied.edit_id)
        assert destination.read_bytes() == dst_original

        moved = prepare(backend, move_op, select=".changes[].diff")
        backend.apply(moved.edit_id)
        assert b"## Source 150\n" not in source.read_bytes()
        moved_bytes = destination.read_bytes()
        assert moved_bytes.index(b"## Source 150\n") < moved_bytes.index(
            b"## Destination 150\n"
        )
        backend.undo(moved.edit_id)
        assert source.read_bytes() == src_original
        assert destination.read_bytes() == dst_original

    _measure(benchmark, workflow)


@pytest.mark.parametrize("referrers", [20, 100])
def test_directory_rename_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, referrers: int
) -> None:
    root = tmp_path.resolve()
    source_dir, dest_dir = root / "docs", root / "guides"
    source_dir.mkdir()
    topic = b"# Topic\n\nBody.\n"
    (source_dir / "topic.md").write_bytes(topic)
    original = b"# Index\n\nSee [topic](docs/topic.md).\n"
    expected = b"# Index\n\nSee [topic](guides/topic.md).\n"
    paths = [root / f"ref-{i:03}.md" for i in range(referrers)]
    for path in paths:
        path.write_bytes(original)
    op = Move(
        source=VfsPath.parse("docs"),
        destination=VfsDestination(path=VfsPath.parse("guides")),
    )
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        preview = prepare(backend, op, select=".changes[].diff")
        backend.apply(preview.edit_id)
        assert not source_dir.exists()
        assert (dest_dir / "topic.md").read_bytes() == topic
        assert all(path.read_bytes() == expected for path in paths)
        backend.undo(preview.edit_id)
        assert not dest_dir.exists()
        assert (source_dir / "topic.md").read_bytes() == topic
        assert all(path.read_bytes() == original for path in paths)

    _measure(benchmark, workflow)


def test_group_archive_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    names = ("plan.md", "state.md", "lessons.md", "one.md", "two.md")
    moves = tuple(
        Move(
            source=VfsPath.parse(name),
            destination=VfsDestination(path=VfsPath.parse(f"archive/{name}")),
        )
        for name in names
    )
    links = "".join(f"[ref]({name})\n" for name in names).encode()
    index = root / "index.md"
    index.write_bytes(links)
    for name in names:
        (root / name).write_bytes(links)
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        preview = prepare(backend, *moves, select=".changes[].diff")
        backend.apply(preview.edit_id)
        assert index.read_bytes() == links.replace(b"](", b"](archive/")
        assert all(
            not (root / name).exists()
            and (root / "archive" / name).read_bytes() == links
            for name in names
        )
        backend.undo(preview.edit_id)
        assert index.read_bytes() == links
        assert all(
            (root / name).read_bytes() == links
            and not (root / "archive" / name).exists()
            for name in names
        )

    _measure(benchmark, workflow)


def test_v4a_patch_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    path = root / "tasks.md"
    original = _document("Section", 100) + b"\n## Release\n\n- Publish\n"
    expected = original.replace(b"- Publish", b"- [x] Publish\n- Announce")
    path.write_bytes(original)
    patch = parse_v4a(
        VfsPath.parse("tasks.md/# Guide/## Release"),
        "@@\n-- Publish\n+- [x] Publish\n+- Announce\n",
    )
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        preview = prepare(backend, patch, select=".changes[].diff")
        backend.apply(preview.edit_id)
        assert path.read_bytes() == expected
        backend.undo(preview.edit_id)
        assert path.read_bytes() == original

    _measure(benchmark, workflow)


def test_heading_move_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    source, destination = root / "guide.md", root / "security" / "auth.md"
    index = root / "index.md"
    link = b"[Auth](guide.md#authentication)\n"
    index.write_bytes(link)
    section = b"## Authentication\n\n[Home](index.md)\n"
    remaining = _document("Section", 100)
    original = remaining + b"\n" + section
    source.write_bytes(original)
    op = Move(
        source=VfsPath.parse("guide.md/# Guide/## Authentication"),
        destination=VfsDestination(path=VfsPath.parse("security/auth.md")),
    )
    backend = Backend.for_workspace(root)

    expected_dest = b"## Authentication\n\n[Home](../index.md)\n"

    def workflow() -> None:
        preview = prepare(backend, op, select=".changes[].diff")
        backend.apply(preview.edit_id)
        assert index.read_bytes() == b"[Auth](security/auth.md#authentication)\n"
        assert destination.read_bytes() == expected_dest
        assert source.read_bytes() == remaining
        backend.undo(preview.edit_id)
        assert index.read_bytes() == link
        assert source.read_bytes() == original
        assert not destination.exists()

    _measure(benchmark, workflow)


@pytest.mark.parametrize("files", [20, 100])
def test_replace_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, files: int
) -> None:
    root = tmp_path.resolve()
    original = b"# Guide\n\nUse colour or `colour`, also called color.\n\n```txt\ncolour\n```\n"
    expected = (
        b"# Guide\n\nUse color or `colour`, also called color.\n\n```txt\ncolour\n```\n"
    )
    paths = [root / f"guide-{i:03}.md" for i in range(files)]
    for path in paths:
        path.write_bytes(original)
    ops = tuple(
        Update(
            target=VfsPath.parse(path.name),
            scope=UpdateScope.PROSE,
            old="colour",
            new="color",
        )
        for path in paths
    )
    backend = Backend.for_workspace(root)

    def workflow() -> None:
        preview = prepare(backend, *ops, select=".changes[].diff")
        backend.apply(preview.edit_id)
        assert all(path.read_bytes() == expected for path in paths)
        backend.undo(preview.edit_id)
        assert all(path.read_bytes() == original for path in paths)

    _measure(benchmark, workflow)
