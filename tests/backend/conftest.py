"""Shared fixtures for backend, query, and storage lifecycle tests."""

from pathlib import Path

import pytest

from mdrefit.storage.filesystem import Snapshot

ATLAS_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "workspace"


@pytest.fixture(scope="session")
def atlas_snapshot() -> Snapshot:
    """Immutable in-memory Snapshot of tests/fixtures/workspace/ loaded once per session."""
    files = {
        p.relative_to(ATLAS_FIXTURE): p.read_bytes()
        for p in ATLAS_FIXTURE.rglob("*")
        if p.is_file()
    }
    return Snapshot(files)


@pytest.fixture
def query_snapshot() -> Snapshot:
    """Standard multi-doc Snapshot used across VFS query and template tests."""
    return Snapshot(
        {
            Path(".gitignore"): b"ignored.md\ndrafts/\n",
            Path("docs/guide.md"): (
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
            Path("docs/toml.md"): (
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
            Path("docs/sub/nested.md"): b"# Nested\n\nNested body.\n",
            Path("docs/ignored.md"): b"# Ignored\n\nHidden.\n",
            Path("docs/drafts/secret.md"): b"# Secret\n\nHidden dir.\n",
            Path("assets/logo.png"): b"\x89PNG\xff",
        },
        frozenset(
            {Path("docs"), Path("docs/sub"), Path("docs/drafts"), Path("assets")}
        ),
    )
