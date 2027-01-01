"""Markdown fragments resolve in the view that consumes each request."""

from pathlib import PurePosixPath

import pytest

from mdrefit.domain.intents import Insert, QuerySource, Step, Update, UpdateScope
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.engine import plan
from mdrefit.errors import Reason
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.assertions import raises_conflict

from .support import commit


def test_fragment_selects_exact_duplicate_with_nested_formatted_heading() -> None:
    source = "# Parent\n## *Été*\none\n## *Été*\ntwo\n"
    workspace = FileSystem(Snapshot({PurePosixPath("a.md"): source.encode()})).workspace
    page = query_vfs(
        workspace,
        VfsQuery(select="[.path,.body,.slug]"),
        root=VfsPath.parse("a.md#%C3%A9t%C3%A9-1"),
    )
    assert page.items == (["a.md/# Parent/## *Été*[2]", "two\n", "été-1"],)


def test_existing_literal_filename_precedes_fragment_lookup() -> None:
    workspace = FileSystem(
        Snapshot(
            {
                PurePosixPath("a.md"): b"# Top\n",
                PurePosixPath("a.md#top"): b"literal",
            }
        )
    ).workspace
    assert query_vfs(workspace, root=VfsPath.parse("a.md#top")).items == ("literal",)


@pytest.mark.parametrize("filename", ["a.md#foo.md", "# Guide.md", "d.md#dir/a.md"])
def test_fragment_on_document_with_a_literal_hash_in_its_name(filename: str) -> None:
    workspace = FileSystem(Snapshot({PurePosixPath(filename): b"# Bar\n"})).workspace
    result = query_vfs(
        workspace, VfsQuery(select=".path"), root=VfsPath.parse(f"{filename}#bar")
    )
    assert result.items == (f"{filename}/# Bar",)


def test_canonical_heading_with_fragment_spelling_stays_literal() -> None:
    workspace = FileSystem(
        Snapshot({PurePosixPath("a.md"): b"# See x.md#bar\n"})
    ).workspace
    address = "a.md/# See x.md#bar"
    assert query_vfs(
        workspace, VfsQuery(select=".path"), root=VfsPath.parse(address)
    ).items == (address,)


def test_fragment_before_requires_a_child_of_the_destination() -> None:
    base = Snapshot({PurePosixPath("a.md"): b"# Top\n## Child\n"})
    slot = VfsDestination.parse("a.md", before="a.md#child")
    with raises_conflict(Reason.CONSTRAINT):
        plan(base, (Step(operation=Insert(content="# New", destination=slot)),))


@pytest.mark.parametrize("target", ["missing.md#top", "a.md#typo", "a.md#child"])
def test_unresolved_destination_never_creates_a_file_or_edits_ancestor(
    target: str,
) -> None:
    base = Snapshot({PurePosixPath("a.md"): b"# Top\n##\n### Child\n"})
    with raises_conflict(Reason.MISSING):
        plan(
            base,
            (
                Step(
                    operation=Insert(
                        content="## Added", destination=VfsDestination.parse(target)
                    )
                ),
            ),
        )


def test_ordered_steps_bind_new_slug_for_generation_and_placement() -> None:
    guide = PurePosixPath("a.md")
    base = Snapshot({guide: b"# Old\n## Last\n"})
    steps = (
        Step(
            operation=Update(
                target=VfsPath.parse("a.md#old"), scope=UpdateScope.HEADING, new="New"
            )
        ),
        Step(
            operation=Insert(
                content=QuerySource(
                    root=VfsPath.parse("a.md#new"), select='"## " + .title'
                ),
                destination=VfsDestination.parse("a.md#new", before="a.md#last"),
            )
        ),
    )
    planned = plan(base, steps)
    assert isinstance(planned, tuple)
    _, applied = commit(base, planned[0])
    assert applied.files[guide] == b"# New\n## New\n\n## Last\n"
