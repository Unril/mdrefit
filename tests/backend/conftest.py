"""Shared fixtures for backend, query, and storage lifecycle tests."""

from pathlib import Path, PurePosixPath

import pytest

from mdrefit.storage.filesystem import Snapshot


@pytest.fixture
def folding_workspace(tmp_path: Path) -> Path:
    """Run case-alias scenarios only where the actual directory folds ASCII case."""
    root = tmp_path / "workspace"
    root.mkdir()
    if not (tmp_path / "WORKSPACE").exists():
        pytest.skip("Temporary directory distinguishes ASCII case variants")
    return root


@pytest.fixture(scope="session")
def atlas_snapshot(atlas_source: Path) -> Snapshot:
    """Immutable in-memory Snapshot of tests/fixtures/workspace/ loaded once per session."""
    files = {
        PurePosixPath(*p.relative_to(atlas_source).parts): p.read_bytes()
        for p in atlas_source.rglob("*")
        if p.is_file()
    }
    return Snapshot(files)


@pytest.fixture
def query_snapshot() -> Snapshot:
    """Standard multi-doc Snapshot used across VFS query and template tests."""
    return Snapshot(
        {
            PurePosixPath(".gitignore"): b"ignored.md\ndrafts/\n",
            PurePosixPath("docs/guide.md"): (
                b"---\n"
                b"title: Guide\n"
                b"status: draft\n"
                b"updated: 2026-12-01\n"
                b"---\n\n"
                b"# Guide\n\n"
                b"Preamble note.\n\n"
                b"## Setup\n\n"
                b"Install with uv.\n\n"
                b"### Notes\n\n"
                b"First notes.\n\n"
                b"### Notes\n\n"
                b"Second notes with marker-needle.\n"
            ),
            PurePosixPath("docs/toml.md"): (
                b"+++\n"
                b'title = "Toml Doc"\n'
                b"date = 2026-12-02\n"
                b"+++\n\n"
                b"# Toml\n\n"
                b"See [Guide](guide.md#setup) and ![Logo](../assets/logo.png).\n"
                b"[Missing](missing.md) [BadFrag](guide.md#nope) [Ext](https://example.com) "
                b"[Out](../../outside.md).\n"
                b"[Ref][r]\n\n"
                b'[r]: <guide.md> "Title"\n'
            ),
            PurePosixPath("docs/sub/nested.md"): b"# Nested\n\nNested body.\n",
            PurePosixPath("docs/ignored.md"): b"# Ignored\n\nHidden.\n",
            PurePosixPath("docs/drafts/secret.md"): b"# Secret\n\nHidden dir.\n",
            PurePosixPath("assets/logo.png"): b"\x89PNG\xff",
        },
        frozenset(
            {
                PurePosixPath("docs"),
                PurePosixPath("docs/sub"),
                PurePosixPath("docs/drafts"),
                PurePosixPath("assets"),
            }
        ),
    )
