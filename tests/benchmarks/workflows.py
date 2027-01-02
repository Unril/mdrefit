"""Opt-in backend benchmarks with deterministic Markdown and real file edits."""

from collections.abc import Callable
from itertools import count
from pathlib import Path
from typing import cast

import pytest
from pytest_benchmark.fixture import BenchmarkFixture

from mdrefit.backend import Backend
from mdrefit.domain.intents import Insert, Move, Operation, Update, UpdateScope
from mdrefit.domain.link_checks import resolve_local_path
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.domain.v4a import parse_v4a
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem
from tests.assertions import snapshot_tree
from tests.backend.support import prepare
from tests.domain.support import scan_links


def _sections(prefix: str, sections: int) -> bytes:
    """Build deterministic sections with lists, fenced examples, and nested headings."""
    blocks = [
        f"## {prefix} {i}\n\n"
        f"Description of {prefix} {i}.\n\n"
        "- First item\n- Second item\n\n"
        "```md\n# Example heading\n```\n\n"
        f"### Details\n\nDetails for {prefix} {i}.\n"
        for i in range(sections)
    ]
    return "\n".join(blocks).encode()


def _document(prefix: str, sections: int) -> bytes:
    return b"# Guide\n\n" + _sections(prefix, sections)


def _measure[T](benchmark: BenchmarkFixture, workflow: Callable[[], T]) -> T:
    """Return the last measured result for untimed verification."""
    # pytest-benchmark does not annotate its callable parameters.
    return cast(T, benchmark.pedantic(workflow, rounds=5, warmup_rounds=1))  # pyright: ignore[reportUnknownMemberType]


def _round_trip(
    benchmark: BenchmarkFixture,
    tmp_path: Path,
    *operations: Operation,
    initial: dict[str, bytes],
    applied: dict[str, bytes],
    preview_text: str | None = None,
) -> None:
    """Verify apply and undo once, then time each round with an empty edit history."""
    root = tmp_path / "workspace"
    root.mkdir()
    for name, raw in initial.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(raw)

    rounds = count()

    def setup() -> tuple[tuple[Backend, Path], dict[str, object]]:
        state = tmp_path / f"state-{next(rounds)}"
        with pytest.MonkeyPatch.context() as env:
            env.setenv("MDREFIT_STATE_DIR", str(state))
            return (Backend.for_workspace(root), state), {}

    def workflow(backend: Backend, state: Path) -> None:
        with pytest.MonkeyPatch.context() as env:
            env.setenv("MDREFIT_STATE_DIR", str(state))
            preview = prepare(backend, *operations, select=".changes[].diff")
            backend.apply(preview.edit_id)
            backend.undo(preview.edit_id)

    def check_workspace(expected: dict[str, bytes]) -> None:
        assert snapshot_tree(root) == expected
        assert {
            path.relative_to(root) for path in root.rglob("*") if path.is_dir()
        } == {
            parent for name in expected for parent in Path(name).parents if parent.parts
        }

    (backend, state), _ = setup()
    with pytest.MonkeyPatch.context() as env:
        env.setenv("MDREFIT_STATE_DIR", str(state))
        preview = prepare(backend, *operations, select=".changes[].diff")
        if preview_text is not None:
            assert preview_text in str(preview.items)
        backend.apply(preview.edit_id)
        check_workspace(applied)
        backend.undo(preview.edit_id)
        check_workspace(initial)
    benchmark.pedantic(workflow, setup=setup, rounds=5, warmup_rounds=1)  # pyright: ignore[reportUnknownMemberType]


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

    query = VfsQuery(select="traverse_fs | documents | .path")

    def scan() -> tuple[object, ...]:
        fs = FileSystem(tmp_path).workspace
        return query_vfs(fs, query).items

    paths = _measure(benchmark, scan)
    assert len(paths) == folders * 101
    assert "docs-0/keep.draft.md" in paths
    assert "docs-0/omit.draft.md" not in paths
    assert "docs-0/private.md" not in paths
    assert "build/topic-0.md" not in paths


@pytest.mark.parametrize("count", [800, 1600])
@pytest.mark.parametrize("suffix", ["", "guide.md)"], ids=["open", "inner-link"])
def test_unclosed_link_destinations(
    benchmark: BenchmarkFixture, count: int, suffix: str
) -> None:
    text = "[x](" * count + suffix

    doc = VfsPath.parse("guide.md")

    def scan() -> list[str]:
        return [
            target[0]
            for link in scan_links(text)
            if (target := resolve_local_path(link, doc)) is not None
        ]

    assert _measure(benchmark, scan) == (["guide.md"] if suffix else [])


def test_titled_links(benchmark: BenchmarkFixture) -> None:
    """Scan one paragraph with many protected titles and one ordinary link."""
    text = '[a](b.md "[example](skip.md)") ' * 2000 + "[real](guide.md)"

    doc = VfsPath.parse("guide.md")

    def scan() -> list[str]:
        return [
            target[0]
            for link in scan_links(text)
            if (target := resolve_local_path(link, doc)) is not None
        ]

    assert _measure(benchmark, scan) == ["b.md"] * 2000 + ["guide.md"]


@pytest.mark.parametrize("sections", [100, 500])
def test_outline(benchmark: BenchmarkFixture, tmp_path: Path, sections: int) -> None:
    root = tmp_path.resolve()
    (root / "guide.md").write_bytes(_document("Section", sections))
    query = VfsQuery(select='traverse | sections | .path + "  L" + (.line | tostring)')

    def workflow() -> tuple[object, ...]:
        fs = FileSystem(root).workspace
        return query_vfs(fs, query, root=VfsPath.parse("guide.md")).items

    items = _measure(benchmark, workflow)
    assert len(items) == 1 + 2 * sections
    assert items[0] == "guide.md/# Guide  L1"
    last = items[-1]
    assert isinstance(last, str)
    assert last.startswith(f"guide.md/# Guide/## Section {sections - 1}/### Details  L")


@pytest.mark.parametrize("sections", [100, 500])
def test_update_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, sections: int
) -> None:
    original = _document("Section", sections)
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
    _round_trip(
        benchmark,
        tmp_path,
        op,
        initial={"guide.md": original},
        applied={"guide.md": expected},
        preview_text="Updated description.",
    )


@pytest.mark.parametrize("move", [False, True], ids=["copy", "move"])
def test_transfer_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, *, move: bool
) -> None:
    src_original = _document("Source", 300)
    dst_original = _document("Destination", 300)

    src_section = VfsPath.parse("source.md/# Guide/## Source 150")
    before_part = VfsPath.parse("destination.md/# Guide/## Destination 150").parts[-1]
    target_dest = VfsDestination(
        path=VfsPath.parse("destination.md/# Guide"), before=before_part
    )
    op = (
        Move(source=src_section, destination=target_dest)
        if move
        else Insert(content=src_section, destination=target_dest)
    )
    start = src_original.index(b"## Source 150\n")
    end = src_original.index(b"## Source 151\n")
    section = src_original[start:end]
    offset = dst_original.index(b"## Destination 150\n")
    _round_trip(
        benchmark,
        tmp_path,
        op,
        initial={"source.md": src_original, "destination.md": dst_original},
        applied={
            "source.md": src_original.replace(section, b"") if move else src_original,
            "destination.md": dst_original[:offset] + section + dst_original[offset:],
        },
    )


@pytest.mark.parametrize("sections", [20, 100])
def test_document_merge_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, sections: int
) -> None:
    """Keep the donor headings at the top level so each one needs placement."""
    donor = _sections("Topic", sections)
    receiver = b"# Handbook\n\nOverview.\n\n"
    _round_trip(
        benchmark,
        tmp_path,
        Move(
            source=VfsPath.parse("topics.md"),
            destination=VfsDestination.parse("handbook.md"),
        ),
        initial={"topics.md": donor, "handbook.md": receiver},
        applied={"handbook.md": receiver + donor},
    )


@pytest.mark.parametrize("referrers", [20, 100])
def test_directory_rename_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, referrers: int
) -> None:
    topic = b"# Topic\n\nBody.\n"
    original = b"# Index\n\nSee [topic](docs/topic.md).\n"
    expected = b"# Index\n\nSee [topic](guides/topic.md).\n"
    paths = [f"ref-{i:03}.md" for i in range(referrers)]
    op = Move(
        source=VfsPath.parse("docs"),
        destination=VfsDestination(path=VfsPath.parse("guides")),
    )
    _round_trip(
        benchmark,
        tmp_path,
        op,
        initial={"docs/topic.md": topic, **dict.fromkeys(paths, original)},
        applied={"guides/topic.md": topic, **dict.fromkeys(paths, expected)},
    )


def test_group_archive_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    names = ("plan.md", "state.md", "lessons.md", "one.md", "two.md")
    moves = tuple(
        Move(
            source=VfsPath.parse(name),
            destination=VfsDestination(path=VfsPath.parse(f"archive/{name}")),
        )
        for name in names
    )
    links = "".join(f"[ref]({name})\n" for name in names).encode()
    _round_trip(
        benchmark,
        tmp_path,
        *moves,
        initial=dict.fromkeys((*names, "index.md"), links),
        applied={
            "index.md": links.replace(b"](", b"](archive/"),
            **{f"archive/{name}": links for name in names},
        },
    )


def test_v4a_patch_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    original = _document("Section", 100) + b"\n## Release\n\n- Publish\n"
    expected = original.replace(b"- Publish", b"- [x] Publish\n- Announce")
    patch = parse_v4a(
        VfsPath.parse("tasks.md/# Guide/## Release"),
        "@@\n-- Publish\n+- [x] Publish\n+- Announce\n",
    )
    _round_trip(
        benchmark,
        tmp_path,
        patch,
        initial={"tasks.md": original},
        applied={"tasks.md": expected},
    )


def test_heading_move_round_trip(benchmark: BenchmarkFixture, tmp_path: Path) -> None:
    link = b"[Auth](guide.md#authentication)\n"
    section = b"## Authentication\n\n[Home](index.md)\n"
    remaining = _document("Section", 100)
    original = remaining + b"\n" + section
    op = Move(
        source=VfsPath.parse("guide.md/# Guide/## Authentication"),
        destination=VfsDestination(path=VfsPath.parse("security/auth.md")),
    )
    _round_trip(
        benchmark,
        tmp_path,
        op,
        initial={"guide.md": original, "index.md": link},
        applied={
            "guide.md": remaining,
            "index.md": b"[Auth](security/auth.md#authentication)\n",
            "security/auth.md": b"## Authentication\n\n[Home](../index.md)\n",
        },
    )


@pytest.mark.parametrize("files", [20, 100])
def test_replace_round_trip(
    benchmark: BenchmarkFixture, tmp_path: Path, files: int
) -> None:
    original = b"# Guide\n\nUse colour or `colour`, also called color.\n\n```txt\ncolour\n```\n"
    expected = (
        b"# Guide\n\nUse color or `colour`, also called color.\n\n```txt\ncolour\n```\n"
    )
    names = [f"guide-{i:03}.md" for i in range(files)]
    ops = tuple(
        Update(
            target=VfsPath.parse(name),
            scope=UpdateScope.PROSE,
            old="colour",
            new="color",
        )
        for name in names
    )
    _round_trip(
        benchmark,
        tmp_path,
        *ops,
        initial=dict.fromkeys(names, original),
        applied=dict.fromkeys(names, expected),
    )
