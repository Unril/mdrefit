"""Focused backend tests over the curated single-file Markdown edge-case fixtures."""

from pathlib import Path
from typing import cast

import pytest

from mdrefit.backend import Backend, WorkspaceRoots
from mdrefit.domain.intents import Insert, Move, Update, UpdateScope
from mdrefit.domain.link_checks import LinkStatus
from mdrefit.domain.paths import VfsDestination, VfsEntryKind, VfsPath
from mdrefit.errors import ConflictError, Reason
from mdrefit.query import QueryTemplate, VfsQuery, query_vfs, walk_vfs

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "markdown"

type SectionExpectation = tuple[str, int, int, int | None]
type FixtureExpectation = tuple[str | None, tuple[SectionExpectation, ...]]

# Independently checked frontmatter path and section (path, level, line, occurrence) inventory.
EXPECTED_OUTLINES: dict[str, FixtureExpectation] = {
    "atx-trailing-whitespace.md": (
        None,
        (("atx-trailing-whitespace.md/# Heading With Trailing", 1, 1, None),),
    ),
    "blockquotes.md": (
        None,
        (
            ("blockquotes.md/# Document", 1, 1, None),
            ("blockquotes.md/# Document/## Main Section", 2, 5, None),
            ("blockquotes.md/# Document/## Another Section", 2, 16, None),
        ),
    ),
    "bom.md": (None, (("bom.md/# BOM Heading", 1, 1, None),)),
    "CHANGELOG.md": (
        None,
        (
            ("CHANGELOG.md/# Changelog", 1, 1, None),
            ("CHANGELOG.md/# Changelog/## \\[Unreleased\\]", 2, 5, None),
            ("CHANGELOG.md/# Changelog/## \\[Unreleased\\]/### Added", 3, 7, None),
            ("CHANGELOG.md/# Changelog/## \\[1.2.0\\] - 2026-04-15", 2, 11, None),
            (
                "CHANGELOG.md/# Changelog/## \\[1.2.0\\] - 2026-04-15/### Added",
                3,
                13,
                None,
            ),
            (
                "CHANGELOG.md/# Changelog/## \\[1.2.0\\] - 2026-04-15/### Fixed",
                3,
                18,
                None,
            ),
            ("CHANGELOG.md/# Changelog/## \\[1.1.0\\] - 2026-02-10", 2, 22, None),
            (
                "CHANGELOG.md/# Changelog/## \\[1.1.0\\] - 2026-02-10/### Added",
                3,
                24,
                None,
            ),
        ),
    ),
    "code-blocks.md": (
        None,
        (
            ("code-blocks.md/# Tutorial", 1, 1, None),
            ("code-blocks.md/# Tutorial/## Python Example", 2, 5, None),
            ("code-blocks.md/# Tutorial/## Markdown Example", 2, 20, None),
            ("code-blocks.md/# Tutorial/## Shell Example", 2, 32, None),
            ("code-blocks.md/# Tutorial/## Real Subsection", 2, 40, None),
            (
                "code-blocks.md/# Tutorial/## Real Subsection/### Real Nested",
                3,
                44,
                None,
            ),
        ),
    ),
    "complex-links.md": (None, (("complex-links.md/# Links", 1, 1, None),)),
    "consecutive-blank-lines.md": (
        None,
        (
            ("consecutive-blank-lines.md/# First", 1, 1, None),
            ("consecutive-blank-lines.md/# First/## Second", 2, 7, None),
        ),
    ),
    "crlf-bom.md": (
        None,
        (
            ("crlf-bom.md/# CRLF with BOM", 1, 1, None),
            ("crlf-bom.md/# CRLF with BOM/## Subsection", 2, 5, None),
        ),
    ),
    "crlf.md": (None, (("crlf.md/# CRLF Heading", 1, 1, None),)),
    "docs-guide.md": (
        "docs-guide.md/@frontmatter.yaml",
        (
            ("docs-guide.md/# User Guide", 1, 6, None),
            ("docs-guide.md/# User Guide/## Getting Started", 2, 10, None),
            (
                "docs-guide.md/# User Guide/## Getting Started/### Requirements",
                3,
                12,
                None,
            ),
            (
                "docs-guide.md/# User Guide/## Getting Started/### Installation",
                3,
                17,
                None,
            ),
            ("docs-guide.md/# User Guide/## Core Concepts", 2, 21, None),
            ("docs-guide.md/# User Guide/## Core Concepts/### Widgets", 3, 23, None),
            ("docs-guide.md/# User Guide/## Core Concepts/### Policies", 3, 27, None),
            ("docs-guide.md/# User Guide/## Reference", 2, 31, None),
            ("docs-guide.md/# User Guide/## Reference/### API", 3, 33, None),
            ("docs-guide.md/# User Guide/## Reference/### CLI", 3, 37, None),
        ),
    ),
    "duplicate-siblings.md": (
        None,
        (
            ("duplicate-siblings.md/# Guide", 1, 1, None),
            ("duplicate-siblings.md/# Guide/## Notes[1]", 2, 5, 1),
            ("duplicate-siblings.md/# Guide/## Notes[1]/### Detail", 3, 9, None),
            ("duplicate-siblings.md/# Guide/## Notes[2]", 2, 13, 2),
            ("duplicate-siblings.md/# Guide/## Notes[2]/### Detail", 3, 17, None),
        ),
    ),
    "empty.md": (None, ()),
    "h6-and-h7.md": (
        None,
        (
            ("h6-and-h7.md/# Level 1", 1, 1, None),
            ("h6-and-h7.md/# Level 1/## Level 2", 2, 3, None),
            ("h6-and-h7.md/# Level 1/## Level 2/### Level 3", 3, 5, None),
            (
                "h6-and-h7.md/# Level 1/## Level 2/### Level 3/#### Level 4",
                4,
                7,
                None,
            ),
            (
                "h6-and-h7.md/# Level 1/## Level 2/### Level 3/#### Level 4/##### Level 5",
                5,
                9,
                None,
            ),
            (
                "h6-and-h7.md/# Level 1/## Level 2/### Level 3/#### Level 4/##### Level 5/###### Level 6",
                6,
                11,
                None,
            ),
        ),
    ),
    "heading-no-body.md": (
        None,
        (
            ("heading-no-body.md/# Empty Body", 1, 1, None),
            ("heading-no-body.md/# Empty Body/## Also Empty", 2, 2, None),
            (
                "heading-no-body.md/# Empty Body/## Also Empty/### Deep Empty",
                3,
                3,
                None,
            ),
        ),
    ),
    "list-owned-headings.md": (
        None,
        (
            ("list-owned-headings.md/# Checklist", 1, 1, None),
            ("list-owned-headings.md/# Checklist/## Item One", 2, 5, None),
            ("list-owned-headings.md/# Checklist/## Item Two", 2, 9, None),
        ),
    ),
    "nested-headings.md": (
        None,
        (
            ("nested-headings.md/# Top", 1, 1, None),
            ("nested-headings.md/# Top/## Section A", 2, 5, None),
            ("nested-headings.md/# Top/## Section A/### Subsection A1", 3, 9, None),
            ("nested-headings.md/# Top/## Section B", 2, 13, None),
        ),
    ),
    "no-trailing-newline.md": (
        None,
        (("no-trailing-newline.md/# No Trailing", 1, 1, None),),
    ),
    "non-heading-hashes.md": (
        None,
        (
            ("non-heading-hashes.md/# Tutorial", 1, 1, None),
            ("non-heading-hashes.md/# Tutorial/## Section with Table", 2, 16, None),
            (
                "non-heading-hashes.md/# Tutorial/## Section with Indented Code",
                2,
                25,
                None,
            ),
            ("non-heading-hashes.md/# Tutorial/## Final Section", 2, 35, None),
        ),
    ),
    "preamble-and-heading.md": (
        None,
        (("preamble-and-heading.md/# First Heading", 1, 5, None),),
    ),
    "preamble-only.md": (None, ()),
    "README.md": (
        None,
        (
            ("README.md/# Widget Service", 1, 1, None),
            ("README.md/# Widget Service/## Installation", 2, 5, None),
            ("README.md/# Widget Service/## Usage", 2, 11, None),
            ("README.md/# Widget Service/## Usage/### Basic", 3, 13, None),
            ("README.md/# Widget Service/## Usage/### Advanced", 3, 20, None),
            ("README.md/# Widget Service/## Configuration", 2, 24, None),
            ("README.md/# Widget Service/## License", 2, 33, None),
        ),
    ),
    "setext-h1.md": (None, (("setext-h1.md/# Title", 1, 1, None),)),
    "setext-h2.md": (None, (("setext-h2.md/## Subtitle", 2, 1, None),)),
    "setext-mixed.md": (
        None,
        (
            ("setext-mixed.md/# Title", 1, 1, None),
            ("setext-mixed.md/# Title/## Section", 2, 6, None),
            ("setext-mixed.md/# Title/## ATX After Setext", 2, 11, None),
        ),
    ),
    "sibling-headings.md": (
        None,
        (
            ("sibling-headings.md/# First", 1, 1, None),
            ("sibling-headings.md/# Second", 1, 5, None),
            ("sibling-headings.md/# Third", 1, 9, None),
        ),
    ),
    "toml-frontmatter.md": (
        "toml-frontmatter.md/@frontmatter.toml",
        (
            ("toml-frontmatter.md/# TOML Guide", 1, 10, None),
            ("toml-frontmatter.md/# TOML Guide/## Config", 2, 14, None),
        ),
    ),
    "trailing-blank-lines.md": (
        None,
        (("trailing-blank-lines.md/# Heading", 1, 1, None),),
    ),
    "unclosed-fence-eof.md": (None, (("unclosed-fence-eof.md/# Guide", 1, 1, None),)),
    "unicode-and-escapes.md": (
        None,
        (
            ("unicode-and-escapes.md/# Café — 日本語", 1, 1, None),
            (
                "unicode-and-escapes.md/# Café — 日本語/## Input\\/Output \\[v1\\] \\\\ C#",
                2,
                5,
                None,
            ),
        ),
    ),
    "yaml-frontmatter.md": (
        "yaml-frontmatter.md/@frontmatter.yaml",
        (("yaml-frontmatter.md/# After Frontmatter", 1, 6, None),),
    ),
}

# Expected (old_bytes, new_bytes) replacement on first heading for Update(scope=HEADING, old=None, new="Updated").
HEADING_ROUND_TRIPS: dict[str, tuple[bytes, bytes]] = {
    "atx-trailing-whitespace.md": (b"# Heading With Trailing   ", b"# Updated"),
    "blockquotes.md": (b"# Document", b"# Updated"),
    "bom.md": (b"# BOM Heading", b"# Updated"),
    "CHANGELOG.md": (b"# Changelog", b"# Updated"),
    "code-blocks.md": (b"# Tutorial", b"# Updated"),
    "complex-links.md": (b"# Links", b"# Updated"),
    "consecutive-blank-lines.md": (b"# First", b"# Updated"),
    "crlf-bom.md": (b"# CRLF with BOM", b"# Updated"),
    "crlf.md": (b"# CRLF Heading", b"# Updated"),
    "docs-guide.md": (b"# User Guide", b"# Updated"),
    "duplicate-siblings.md": (b"# Guide", b"# Updated"),
    "h6-and-h7.md": (b"# Level 1", b"# Updated"),
    "heading-no-body.md": (b"# Empty Body", b"# Updated"),
    "list-owned-headings.md": (b"# Checklist", b"# Updated"),
    "nested-headings.md": (b"# Top", b"# Updated"),
    "no-trailing-newline.md": (b"# No Trailing", b"# Updated"),
    "non-heading-hashes.md": (b"# Tutorial", b"# Updated"),
    "preamble-and-heading.md": (b"# First Heading", b"# Updated"),
    "README.md": (b"# Widget Service", b"# Updated"),
    "setext-h1.md": (b"Title\n=====", b"Updated\n====="),
    "setext-h2.md": (b"Subtitle\n--------", b"Updated\n--------"),
    "setext-mixed.md": (b"Title\n=====", b"Updated\n====="),
    "sibling-headings.md": (b"# First", b"# Updated"),
    "toml-frontmatter.md": (b"# TOML Guide", b"# Updated"),
    "trailing-blank-lines.md": (b"# Heading", b"# Updated"),
    "unclosed-fence-eof.md": (b"# Guide", b"# Updated"),
    "unicode-and-escapes.md": ("# Café — 日本語".encode(), b"# Updated"),
    "yaml-frontmatter.md": (b"# After Frontmatter", b"# Updated"),
}


def _copy_fixture(tmp_path: Path, name: str) -> tuple[Path, bytes]:
    raw = (FIXTURES / name).read_bytes()
    target = tmp_path / name
    target.write_bytes(raw)
    return target, raw


def test_markdown_fixture_corpus_and_encodings() -> None:
    """Guard completeness and exact raw encoding/whitespace traits on disk."""
    disk_files = {p.name for p in FIXTURES.glob("*.md")}
    assert len(disk_files) == 30
    assert disk_files == EXPECTED_OUTLINES.keys()
    assert set(HEADING_ROUND_TRIPS) == disk_files - {"empty.md", "preamble-only.md"}

    bom = (FIXTURES / "bom.md").read_bytes()
    assert bom.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in bom

    crlf = (FIXTURES / "crlf.md").read_bytes()
    assert not crlf.startswith(b"\xef\xbb\xbf")
    assert crlf.count(b"\r\n") == crlf.count(b"\n") > 0

    crlf_bom = (FIXTURES / "crlf-bom.md").read_bytes()
    assert crlf_bom.startswith(b"\xef\xbb\xbf")
    assert crlf_bom.count(b"\r\n") == crlf_bom.count(b"\n") > 0

    assert (FIXTURES / "empty.md").read_bytes() == b""
    assert not (FIXTURES / "no-trailing-newline.md").read_bytes().endswith(b"\n")
    assert not (FIXTURES / "unclosed-fence-eof.md").read_bytes().endswith(b"\n")
    assert (
        (FIXTURES / "atx-trailing-whitespace.md")
        .read_bytes()
        .startswith(b"# Heading With Trailing   \n")
    )
    assert (FIXTURES / "trailing-blank-lines.md").read_bytes().endswith(b"\n\n\n")


@pytest.mark.parametrize("name", sorted(EXPECTED_OUTLINES))
def test_walk_vfs_fixture_structures(name: str) -> None:
    """walk_vfs returns exact sections, frontmatter, levels, lines, and occurrences."""
    workspace = Backend.open_workspace_for_roots(WorkspaceRoots(explicit=str(FIXTURES)))
    nodes = list(walk_vfs(workspace, VfsQuery(root=VfsPath.parse(name))))
    expected_fm, expected_sections = EXPECTED_OUTLINES[name]

    actual_fm = [str(n.path) for n in nodes if n.kind is VfsEntryKind.FRONTMATTER]
    assert actual_fm == ([expected_fm] if expected_fm is not None else [])

    actual_sections = [
        (str(n.path), n.level, n.line, n.occurrence)
        for n in nodes
        if n.kind is VfsEntryKind.SECTION
    ]
    assert actual_sections == list(expected_sections)


@pytest.mark.parametrize("name", sorted(HEADING_ROUND_TRIPS))
def test_backend_fixture_heading_round_trip(tmp_path: Path, name: str) -> None:
    """Backend preview -> apply -> undo round-trips every headed fixture byte-for-byte."""
    doc_path, original = _copy_fixture(tmp_path, name)
    old_bytes, new_bytes = HEADING_ROUND_TRIPS[name]
    expected = original.replace(old_bytes, new_bytes, 1)
    assert expected != original

    backend = Backend.for_workspace(tmp_path)
    first_section = VfsPath.parse(EXPECTED_OUTLINES[name][1][0][0])
    preview = backend.prepare(
        Update(target=first_section, scope=UpdateScope.HEADING, old=None, new="Updated")
    )
    backend.apply(preview.edit_id)
    assert doc_path.read_bytes() == expected

    backend.undo(preview.edit_id)
    assert doc_path.read_bytes() == original


@pytest.mark.parametrize(
    ("name", "new", "expected_old", "expected_new"),
    [
        pytest.param(
            "setext-h1.md",
            "Updated",
            b"Title\n=====",
            b"Updated\n=====",
            id="preserve-setext-h1",
        ),
        pytest.param(
            "setext-h2.md",
            "Updated",
            b"Subtitle\n--------",
            b"Updated\n--------",
            id="preserve-setext-h2",
        ),
        pytest.param(
            "setext-h1.md",
            "Updated\n-----",
            b"Title\n=====",
            b"Updated\n-----",
            id="explicit-setext-level-change",
        ),
        pytest.param(
            "setext-h1.md",
            "# Updated",
            b"Title\n=====",
            b"# Updated",
            id="explicit-atx-conversion",
        ),
    ],
)
def test_whole_heading_update_setext_styles(
    tmp_path: Path,
    name: str,
    new: str,
    expected_old: bytes,
    expected_new: bytes,
) -> None:
    """Whole-heading updates preserve Setext underlines and accept explicit Setext/ATX syntax."""
    doc_path, original = _copy_fixture(tmp_path, name)
    backend = Backend.for_workspace(tmp_path)
    target = VfsPath.parse(EXPECTED_OUTLINES[name][1][0][0])
    preview = backend.prepare(
        Update(target=target, scope=UpdateScope.HEADING, old=None, new=new)
    )
    backend.apply(preview.edit_id)
    assert doc_path.read_bytes() == original.replace(expected_old, expected_new, 1)
    backend.undo(preview.edit_id)
    assert doc_path.read_bytes() == original


def test_whole_heading_update_atx_to_setext_and_invalid_inputs(tmp_path: Path) -> None:
    """Explicit Setext converts ATX headings; invalid bare/multi-line inputs are rejected."""
    atx_path = tmp_path / "atx.md"
    atx_original = b"# Alpha\n\nBody.\n"
    atx_path.write_bytes(atx_original)
    backend = Backend.for_workspace(tmp_path)
    preview = backend.prepare(
        Update(
            target=VfsPath.parse("atx.md/# Alpha"),
            scope=UpdateScope.HEADING,
            old=None,
            new="Updated\n=====",
        )
    )
    backend.apply(preview.edit_id)
    assert atx_path.read_bytes() == b"Updated\n=====\n\nBody.\n"
    backend.undo(preview.edit_id)
    assert atx_path.read_bytes() == atx_original


@pytest.mark.parametrize(
    "invalid",
    ["", "   ", "> quote", "---", "Updated\n"],
    ids=["empty", "spaces", "blockquote", "rule", "trailing-newline"],
)
def test_whole_heading_update_rejects_invalid_replacements(
    tmp_path: Path, invalid: str
) -> None:
    """HEADING replacement rejects blank, blockquote, thematic-break, and multiline values."""
    _copy_fixture(tmp_path, "setext-h1.md")
    backend = Backend.for_workspace(tmp_path)
    with pytest.raises(ConflictError) as exc:
        backend.prepare(
            Update(
                target=VfsPath.parse("setext-h1.md/# Title"),
                scope=UpdateScope.HEADING,
                old=None,
                new=invalid,
            )
        )
    assert exc.value.reason is Reason.CONSTRAINT


@pytest.mark.parametrize("name", ["empty.md", "preamble-only.md"])
@pytest.mark.parametrize(
    "content",
    ["# Added\n\nSection body.\n", VfsPath.parse("source.md/# Added")],
    ids=["inline-literal", "cross-file-copy"],
)
def test_headingless_fixtures_insert_copy_and_undo(
    tmp_path: Path, name: str, content: str | VfsPath
) -> None:
    """Empty and preamble-only fixtures accept Insert and cross-file copy with exact bytes and undo."""
    dest_path, original = _copy_fixture(tmp_path, name)
    (tmp_path / "source.md").write_bytes(b"# Added\n\nSection body.\n")
    backend = Backend.for_workspace(tmp_path)

    preview = backend.prepare(
        Insert(content=content, destination=VfsDestination(VfsPath.parse(name)))
    )
    backend.apply(preview.edit_id)
    expected_prefix = original + (
        b"\n" if original and not original.endswith(b"\n") else b""
    )
    assert dest_path.read_bytes() == expected_prefix + b"# Added\n\nSection body.\n"
    backend.undo(preview.edit_id)
    assert dest_path.read_bytes() == original


@pytest.mark.parametrize(
    "scope", [UpdateScope.BODY, UpdateScope.ALL], ids=["body", "all"]
)
def test_toml_frontmatter_fixture_update_and_undo(
    tmp_path: Path, scope: UpdateScope
) -> None:
    """TOML frontmatter updates preserve +++ delimiters and body bytes on apply and undo."""
    doc_path, original = _copy_fixture(tmp_path, "toml-frontmatter.md")
    backend = Backend.for_workspace(tmp_path)
    target = VfsPath.parse("toml-frontmatter.md/@frontmatter.toml")
    preview = backend.prepare(
        Update(
            target=target,
            scope=scope,
            old="draft = false",
            new="draft = true",
        )
    )
    backend.apply(preview.edit_id)
    updated = doc_path.read_bytes()
    assert updated == original.replace(b"draft = false", b"draft = true")
    assert updated.startswith(b"+++\n")
    backend.undo(preview.edit_id)
    assert doc_path.read_bytes() == original


def test_duplicate_siblings_fixture_disambiguation_and_undo(tmp_path: Path) -> None:
    """Duplicate sibling headings reject unindexed paths and update only [2] when addressed."""
    doc_path, original = _copy_fixture(tmp_path, "duplicate-siblings.md")
    backend = Backend.for_workspace(tmp_path)
    with pytest.raises(ConflictError) as exc:
        backend.prepare(
            Update(
                target=VfsPath.parse("duplicate-siblings.md/# Guide/## Notes"),
                scope=UpdateScope.BODY,
                old="notes body.",
                new="changed.",
            )
        )
    assert exc.value.reason is Reason.AMBIGUOUS

    preview = backend.prepare(
        Update(
            target=VfsPath.parse("duplicate-siblings.md/# Guide/## Notes[2]"),
            scope=UpdateScope.BODY,
            old="Second notes body.",
            new="Updated second notes.",
        )
    )
    backend.apply(preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"Second notes body.", b"Updated second notes."
    )
    backend.undo(preview.edit_id)
    assert doc_path.read_bytes() == original


def test_list_owned_headings_fixture_edits_and_guard(tmp_path: Path) -> None:
    """List-owned headings edit cleanly in place and reject replacements escaping the list."""
    doc_path, original = _copy_fixture(tmp_path, "list-owned-headings.md")
    backend = Backend.for_workspace(tmp_path)
    target = VfsPath.parse("list-owned-headings.md/# Checklist/## Item One")

    head_preview = backend.prepare(
        Update(target=target, scope=UpdateScope.HEADING, old="One", new="Alpha")
    )
    backend.apply(head_preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"- ## Item One", b"- ## Item Alpha"
    )
    backend.undo(head_preview.edit_id)
    assert doc_path.read_bytes() == original

    body_preview = backend.prepare(
        Update(
            target=target,
            scope=UpdateScope.BODY,
            old="First item body.",
            new="Updated first item.",
        )
    )
    backend.apply(body_preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"First item body.", b"Updated first item."
    )
    backend.undo(body_preview.edit_id)
    assert doc_path.read_bytes() == original

    with pytest.raises(ConflictError) as exc:
        backend.prepare(
            Update(
                target=target,
                scope=UpdateScope.BODY,
                old="First item body.",
                new="\nUnindented breakout.\n",
            )
        )
    assert exc.value.reason is Reason.CONSTRAINT


def test_h6_and_h7_fixture_depth_ceiling(tmp_path: Path) -> None:
    """H7+ lines belong to H6's body while nesting under H6 is rejected."""
    doc_path, original = _copy_fixture(tmp_path, "h6-and-h7.md")
    backend = Backend.for_workspace(tmp_path)
    h6 = VfsPath.parse(
        "h6-and-h7.md/# Level 1/## Level 2/### Level 3/#### Level 4/##### Level 5/###### Level 6"
    )
    preview = backend.prepare(
        Update(
            target=h6,
            scope=UpdateScope.BODY,
            old="####### Level seven is paragraph text.",
            new="####### Still paragraph text.",
        )
    )
    backend.apply(preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"####### Level seven is paragraph text.",
        b"####### Still paragraph text.",
    )
    backend.undo(preview.edit_id)
    assert doc_path.read_bytes() == original

    with pytest.raises(ConflictError) as exc:
        backend.prepare(
            Insert(
                content="### Too deep\n\nBody.\n",
                destination=VfsDestination(h6),
            )
        )
    assert exc.value.reason is Reason.CONSTRAINT


def test_unclosed_fence_eof_fixture_insert_refused(tmp_path: Path) -> None:
    """Inserting after an unclosed EOF fence is refused with CONSTRAINT naming the fence line."""
    doc_path, original = _copy_fixture(tmp_path, "unclosed-fence-eof.md")
    backend = Backend.for_workspace(tmp_path)
    with pytest.raises(ConflictError) as exc:
        backend.prepare(
            Insert(
                content="## After\n\nNew section.\n",
                destination=VfsDestination(VfsPath.parse("unclosed-fence-eof.md")),
            )
        )
    assert exc.value.reason is Reason.CONSTRAINT
    assert "line 3" in str(exc.value)
    assert doc_path.read_bytes() == original


def test_complex_links_fixture_check_and_rebase(tmp_path: Path) -> None:
    """broken_links, links templates, and file-move link rebasing handle badges, angle brackets, and refs."""
    links_path, links_original = _copy_fixture(tmp_path, "complex-links.md")
    _copy_fixture(tmp_path, "README.md")
    _copy_fixture(tmp_path, "docs-guide.md")
    backend = Backend.for_workspace(tmp_path)
    workspace = backend.open_workspace()

    broken = query_vfs(
        workspace,
        VfsQuery(
            root=VfsPath.parse("complex-links.md"),
            template=QueryTemplate.BROKEN_LINKS,
        ),
    )
    broken_records = cast(list[dict[str, object]], list(broken.items))
    assert [(r["target"], r["status"]) for r in broken_records] == [
        ("badge.png", LinkStatus.BROKEN_FILE.value)
    ]

    all_links = query_vfs(
        workspace,
        VfsQuery(
            root=VfsPath.parse("complex-links.md"),
            template=QueryTemplate.LINKS,
        ),
    )
    all_records = cast(list[dict[str, object]], list(all_links.items))
    statuses = {(r["target"], r["status"]) for r in all_records}
    assert ("badge.png", "broken_file") in statuses
    assert ("README.md#installation", "ok") in statuses
    assert ("docs-guide.md#getting-started", "ok") in statuses
    assert ("docs-guide.md", "ok") in statuses
    assert ("https://example.com", "external") in statuses
    assert all(r["target"] != "missing.md" for r in all_records)

    preview = backend.prepare(
        Move(
            source=VfsPath.parse("docs-guide.md"),
            destination=VfsDestination(VfsPath.parse("guides/docs-guide.md")),
        )
    )
    backend.apply(preview.edit_id)
    updated = links_path.read_bytes()
    assert b"<guides/docs-guide.md#getting-started>" in updated
    assert b"[guide]: guides/docs-guide.md" in updated
    backend.undo(preview.edit_id)
    assert links_path.read_bytes() == links_original


def test_unicode_and_escapes_fixture_round_trip(tmp_path: Path) -> None:
    """Escaped VfsPaths with Unicode, slashes, brackets, backslashes, and C# round-trip cleanly."""
    doc_path, original = _copy_fixture(tmp_path, "unicode-and-escapes.md")
    backend = Backend.for_workspace(tmp_path)
    escaped = VfsPath.parse(
        "unicode-and-escapes.md/# Café — 日本語/## Input\\/Output \\[v1\\] \\\\ C#"
    )

    body_preview = backend.prepare(
        Update(
            target=escaped,
            scope=UpdateScope.BODY,
            old="Escaped path heading body.",
            new="Updated UTF-8 body — 完了.",
        )
    )
    backend.apply(body_preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"Escaped path heading body.",
        "Updated UTF-8 body — 完了.".encode(),
    )
    backend.undo(body_preview.edit_id)
    assert doc_path.read_bytes() == original

    head_preview = backend.prepare(
        Update(
            target=escaped,
            scope=UpdateScope.HEADING,
            old=None,
            new="Input/Output [v2] \\ F#",
        )
    )
    backend.apply(head_preview.edit_id)
    assert doc_path.read_bytes() == original.replace(
        b"## Input/Output [v1] \\ C#",
        b"## Input/Output [v2] \\ F#",
    )
    backend.undo(head_preview.edit_id)
    assert doc_path.read_bytes() == original
