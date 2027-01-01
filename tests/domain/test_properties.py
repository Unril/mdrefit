"""Pure-domain property-based tests shared across Hypothesis, HypoFuzz, and CrossHair."""

from itertools import pairwise
from typing import Literal

import pytest
from hypothesis import event, example, given, target
from hypothesis import strategies as st

from mdrefit.domain.documents import Document
from mdrefit.domain.edits import CharOffset
from mdrefit.domain.frontmatter import Frontmatter, FrontmatterFormat
from mdrefit.domain.paths import (
    VfsPath,
    VfsPathPart,
    address_parts,
    escape_part,
    glob_matches_parts,
    glob_may_match_under_parts,
)
from mdrefit.domain.text import (
    FileTextFormat,
    Span,
    contains_offset,
    line_offsets,
    merge_overlapping_spans,
    missing_blank_separator,
    source_lines,
    split_lines_keepends,
)
from mdrefit.domain.v4a import parse_v4a
from mdrefit.errors import InputError, InputErrorCode
from tests.domain.support import scan_links
from tests.op_strategies import PLAIN_WORD

_SPAN_ITEM = st.tuples(
    st.integers(min_value=0, max_value=120),
    st.integers(min_value=0, max_value=120),
).map(lambda pair: (CharOffset(min(pair)), CharOffset(max(pair))))
_LF_TEXT = st.text(alphabet=st.sampled_from("abc \n\t#"), max_size=40)
_SEGMENT_CHARS = "abcxyz0123456789 _-./\\[]#"
_DISK_FIRST = "abcdefghijklmnopqrstuvwxyz0123456789_-"
_DISK_BODY = "abcdefghijklmnopqrstuvwxyz0123456789._- "
_HEADING_END = "abcdefghijklmnopqrstuvwxyz0123456789-_\\"
_HEADING_MID = "abcdefghijklmnopqrstuvwxyz0123456789 -_/\\[]#"
_MD_ADV_CHARS = "#-=~`[]():>+\\\n!<>abc "
_GLOB_SEG_LITERALS = ("docs", "notes", "a.md", "b.md", "guide.md", "sub")


@st.composite
def _disk_segments(draw: st.DrawFn) -> str:
    """Build valid physical names without '.', '..', '/', or drive prefixes."""
    first = draw(st.sampled_from(_DISK_FIRST))
    rest = draw(st.text(alphabet=st.sampled_from(_DISK_BODY), max_size=10))
    return first + rest


@st.composite
def _heading_titles(draw: st.DrawFn) -> str:
    """Build non-empty heading titles with non-space endpoints without filtering."""
    start = draw(st.sampled_from(_HEADING_END))
    if not draw(st.booleans()):
        return start
    mid = draw(st.text(alphabet=st.sampled_from(_HEADING_MID), max_size=12))
    end = draw(st.sampled_from(_HEADING_END))
    return start + mid + end


@st.composite
def _vfs_paths(draw: st.DrawFn) -> VfsPath:
    physical_names = draw(st.lists(_disk_segments(), min_size=1, max_size=3))
    parts = [VfsPathPart(name) for name in physical_names]
    tail_kind = draw(
        st.sampled_from(("none", "yaml", "toml", "references", "headings"))
    )
    if tail_kind == "yaml":
        parts.append(VfsPathPart("@frontmatter.yaml"))
    elif tail_kind == "toml":
        parts.append(VfsPathPart("@frontmatter.toml"))
    elif tail_kind == "references":
        parts.append(VfsPathPart("@references"))
    elif tail_kind == "headings":
        depth = draw(st.integers(min_value=1, max_value=3))
        for _ in range(depth):
            level = draw(st.integers(min_value=1, max_value=6))
            title = draw(_heading_titles())
            occ = draw(st.none() | st.integers(min_value=1, max_value=5))
            parts.append(VfsPathPart.heading(title, level, occurrence=occ))
    return VfsPath(tuple(parts))


def _frontmatter_chunk(draw: st.DrawFn) -> str:
    kind = draw(st.sampled_from(("none", "yaml_dash", "yaml_dots", "toml")))
    if kind == "none":
        return ""
    title = draw(PLAIN_WORD)
    if kind == "yaml_dash":
        return f"---\ntitle: {title}\n---\n\n"
    if kind == "yaml_dots":
        return f"---\ntitle: {title}\n...\n\n"
    return f'+++\ntitle = "{title}"\n+++\n\n'


def _section_chunk(draw: st.DrawFn, index: int) -> str:
    heading = draw(PLAIN_WORD)
    body_word = draw(PLAIN_WORD)
    if draw(st.sampled_from(("atx", "atx_close", "setext"))) == "setext":
        underline = "===" if index == 0 else "---"
        head = f"{heading}\n{underline}\n\n"
    elif index == 0:
        head = f"# {heading} #\n\n"
    else:
        level = draw(st.integers(min_value=1, max_value=6))
        head = f"{'#' * level} {heading}\n\n"
    chunks = [head, f"See [{body_word}](other.md#{body_word}) and \\![esc](x.md).\n\n"]
    kind = draw(st.sampled_from(("none", "fence_bt", "fence_tilde", "ref", "image")))
    if kind == "fence_bt":
        chunks.append(f"```py\nx = {index}\n```\n\n")
    elif kind == "fence_tilde":
        chunks.append(f"~~~md\n# not a heading {index}\n~~~\n\n")
    elif kind == "ref":
        chunks.append(f"Ref [label][r{index}].\n\n[r{index}]: other.md\n\n")
    elif kind == "image":
        chunks.append(f"![img](img-{index}.png)\n\n")
    return "".join(chunks)


@st.composite
def _markdown_documents(draw: st.DrawFn) -> str:
    chunks = [_frontmatter_chunk(draw)]
    if draw(st.booleans()):
        chunks.append(f"{draw(PLAIN_WORD)} intro.\n\n")
    count = draw(st.integers(min_value=1, max_value=4))
    chunks.extend(_section_chunk(draw, index) for index in range(count))
    if draw(st.booleans()):
        # Include duplicate sibling heading coverage and optional unclosed fence.
        chunks.append("## Dup\n\nA.\n\n## Dup\n\nB.\n\n")
    if draw(st.booleans()):
        chunks.append("```txt\nunclosed at eof\n")
    result = "".join(chunks)
    if draw(st.booleans()):
        return result.removesuffix("\n")
    return result


@st.composite
def _glob_patterns(draw: st.DrawFn) -> str:
    token = st.sampled_from((*_GLOB_SEG_LITERALS, "*.md", "?.md", "*", "**"))
    return "/".join(draw(st.lists(token, min_size=1, max_size=4)))


# ---------------------------------------------------------------------------
# Pure-Python symbolic-safe properties (Hypothesis + HypoFuzz + CrossHair)
# ---------------------------------------------------------------------------


@pytest.mark.crosshair
@example(spans=[], probe=0)
@example(
    spans=[(CharOffset(0), CharOffset(3)), (CharOffset(3), CharOffset(5))],
    probe=3,
)
@given(spans=st.lists(_SPAN_ITEM, max_size=8), probe=st.integers(-2, 125))
def test_merge_overlapping_spans_invariants(spans: list[Span], probe: int) -> None:
    """Merged spans are sorted, non-overlapping, adjacent-preserving, and idempotent."""
    merged = merge_overlapping_spans(spans)
    for prev, curr in pairwise(merged):
        assert prev[1] <= curr[0]
    assert merge_overlapping_spans(merged) == merged
    expected = any(start <= probe < end for start, end in spans)
    assert contains_offset(merged, probe) is expected
    # Adjacent non-straddled boundaries must remain unmerged.
    boundaries = {pos for start, end in spans for pos in (start, end)}
    for boundary in boundaries:
        if not any(start < boundary < end for start, end in spans):
            assert not any(start < boundary < end for start, end in merged)


@pytest.mark.crosshair
@example(text="", bom=True, newline="\r\n")
@example(text="a\nb\n", bom=False, newline="\r\n")
@given(
    text=st.text(alphabet=st.sampled_from("abc \n\t#"), max_size=40),
    bom=st.booleans(),
    newline=st.sampled_from(("\n", "\r\n")),
)
def test_file_text_format_roundtrip(
    text: str, bom: bool, newline: Literal["\n", "\r\n"]
) -> None:
    """UTF-8 BOM and uniform LF/CRLF round-trip cleanly."""
    encoded = FileTextFormat(bom, newline).encode(text)
    decoded, fmt = FileTextFormat.decode(encoded)
    assert decoded == text
    assert fmt.bom is bom
    expected_nl = newline if "\n" in text else "\n"
    assert fmt.newline == expected_nl


@example(lines=[("", "\n"), ("é", "\n")], bom=True, tail="")
@given(
    lines=st.lists(
        st.tuples(
            st.text(alphabet="abcé文", max_size=6), st.sampled_from(("\n", "\r\n"))
        ),
        min_size=1,
        max_size=8,
    ),
    bom=st.booleans(),
    tail=st.sampled_from(("", "尾")),
)
def test_mixed_line_endings_decode_and_raw_offsets(
    lines: list[tuple[str, str]], *, bom: bool, tail: str
) -> None:
    other_break = "\n" if lines[0][1] == "\r\n" else "\r\n"
    lines = [*lines, ("文", other_break)]
    chunks = [line + ending for line, ending in lines]
    if bom:
        chunks[0] = "\ufeff" + chunks[0]
    if tail:
        chunks.append(tail)
    raw_text = "".join(chunks)

    raw = raw_text.encode()
    assert FileTextFormat.detect_newline(raw) == "mixed"
    decoded, fmt = FileTextFormat.decode(raw)
    assert decoded == "".join(line + "\n" for line, _ in lines) + tail
    assert fmt == FileTextFormat(bom, "\n")
    assert [raw_text[a:b] for a, b in pairwise(line_offsets(raw_text))] == chunks


@pytest.mark.crosshair
@example(text="")
@example(text="\n")
@example(text="a\nb")
@given(text=_LF_TEXT)
def test_line_offsets_and_split_lines_invariants(text: str) -> None:
    """LF splitting reconstructs text exactly and line_offsets slices match lines."""
    keepends = split_lines_keepends(text)
    assert "".join(keepends) == text
    lines = source_lines(text)
    starts = line_offsets(text, lines)
    assert starts[0] == 0
    assert starts[-1] == len(text)
    assert len(starts) == len(lines) + 1
    assert all(a <= b for a, b in pairwise(starts))
    assert [text[a:b].removesuffix("\n") for a, b in pairwise(starts)] == list(lines)
    if text:
        assert [text[a:b] for a, b in pairwise(starts)] == keepends


@pytest.mark.crosshair
@example(text="")
@example(text="x")
@example(text="x\n")
@example(text="x\n\n")
@given(text=_LF_TEXT)
def test_missing_blank_separator_reaches_double_newline(text: str) -> None:
    """Separator always reaches two trailing LFs in at most two characters idempotently."""
    sep = missing_blank_separator(text)
    combined = text + sep
    assert combined.endswith("\n\n")
    assert len(sep) <= 2
    assert missing_blank_separator(combined) == ""


@pytest.mark.crosshair
@example(segments=[("docs", None), ("## C# / [a\\b]", 2)])
@given(
    segments=st.lists(
        st.tuples(
            st.text(alphabet=st.sampled_from(_SEGMENT_CHARS), min_size=1, max_size=10),
            st.none() | st.integers(min_value=1, max_value=9),
        ),
        min_size=1,
        max_size=4,
    )
)
def test_escape_and_address_parts_roundtrip(
    segments: list[tuple[str, int | None]],
) -> None:
    """Escaped segments joined with '/' round-trip through address_parts."""
    encoded = "/".join(
        escape_part(name) if occ is None else f"{escape_part(name)}[{occ}]"
        for name, occ in segments
    )
    assert list(address_parts(encoded)) == segments


def test_glob_pruning_positive_and_negative_examples() -> None:
    """Pin concrete match/prune cases so the sound-pruning property cannot pass vacuously."""
    assert glob_matches_parts(("docs", "sub", "guide.md"), "docs/**/*.md") is True
    assert glob_may_match_under_parts(("docs",), "docs/**/*.md") is True
    assert glob_may_match_under_parts(("docs", "sub"), "docs/**/*.md") is True
    assert glob_may_match_under_parts(("notes",), "docs/**/*.md") is False
    # R04: glob.translate + re.IGNORECASE avoids Windows fnmatch normcase lowering [Z-a] to [z-a].
    assert glob_matches_parts(("_foo.md",), "[Z-a]*.md", case_insensitive=True) is True
    assert glob_matches_parts(("Foo.md",), "[a-z]*.md", case_insensitive=True) is True
    assert glob_matches_parts(("Foo.md",), "[a-z]*.md", case_insensitive=False) is False


@given(
    parts=st.lists(st.sampled_from(_GLOB_SEG_LITERALS), min_size=1, max_size=4).map(
        tuple
    ),
    pattern=_glob_patterns(),
)
def test_glob_pruning_is_sound(parts: tuple[str, ...], pattern: str) -> None:
    """Whenever a path matches a glob, every strict ancestor passes prefix pruning."""
    matched = glob_matches_parts(parts, pattern)
    event("glob:match" if matched else "glob:miss")
    if matched:
        for length in range(len(parts)):
            assert glob_may_match_under_parts(parts[:length], pattern)


# ---------------------------------------------------------------------------
# Parser, frontmatter, links, and V4A parse properties
# ---------------------------------------------------------------------------


@example(
    path=VfsPath(
        (
            VfsPathPart("docs"),
            VfsPathPart("guide.md"),
            VfsPathPart.heading("C# / [a\\b]", 2, occurrence=2),
        )
    )
)
@given(path=_vfs_paths())
def test_vfspath_parse_roundtrip(path: VfsPath) -> None:
    """Valid physical and virtual VfsPaths survive str() -> parse()."""
    assert VfsPath.parse(str(path)) == path


@given(raw=st.text(max_size=80))
def test_vfspath_parse_arbitrary_text_typed_errors(raw: str) -> None:
    """Arbitrary text either yields a round-trippable VfsPath or INVALID_PATH."""
    parsed: VfsPath | None = None
    error_code: InputErrorCode | None = None
    try:
        parsed = VfsPath.parse(raw)
    except InputError as exc:
        error_code = exc.code
    if error_code is not None:
        event("vfspath:invalid")
        assert error_code is InputErrorCode.INVALID_PATH
        return
    event("vfspath:parsed")
    assert parsed is not None
    assert VfsPath.parse(str(parsed)) == parsed


@pytest.mark.parametrize(
    ("source", "expected_format", "expected_data"),
    [
        ("---\ntitle: Hi\n---\n\n# Body\n", FrontmatterFormat.YAML, {"title": "Hi"}),
        ("---\ntitle: Hi\n...\n\n# Body\n", FrontmatterFormat.YAML, {"title": "Hi"}),
        (
            '+++\ntitle = "Hi"\n+++\n\n# Body\n',
            FrontmatterFormat.TOML,
            {"title": "Hi"},
        ),
    ],
    ids=["yaml-dash", "yaml-dots", "toml"],
)
def test_frontmatter_extract_known_positive_examples(
    source: str, expected_format: FrontmatterFormat, expected_data: dict[str, object]
) -> None:
    """Known YAML/TOML headers must be extracted rather than returning None."""
    fm, body = Frontmatter.extract(source)
    assert fm is not None
    assert fm.format is expected_format
    assert fm.data() == expected_data
    assert fm.render() + body == source


@given(
    source=st.lists(
        st.sampled_from(
            ("---\n", "...\n", "+++\n", "k: v\n", 'k = "v"\n', "\n", "# H\n")
        ),
        max_size=8,
    ).map("".join)
)
def test_frontmatter_extract_lossless(source: str) -> None:
    """Frontmatter.extract partitions source losslessly and .data() never crashes."""
    fm, body = Frontmatter.extract(source)
    if fm is None:
        event("frontmatter:none")
        assert body == source
        return
    event(f"frontmatter:{fm.format.value}")
    assert fm.render() + body == source
    parsed = fm.data()
    assert parsed is None or isinstance(parsed, frozendict)


@given(source=_markdown_documents())
def test_document_parse_lossless_roundtrip(source: str) -> None:
    """Structured Markdown documents with frontmatter, fences, and links round-trip."""
    doc = Document.parse(source)
    target(float(len(doc.children)), label="doc_root_sections")
    assert doc.render() == source


def test_document_parse_accepts_standard_document() -> None:
    """Baseline positive parse check alongside the adversarial fuzz property."""
    source = "# Guide\n\nIntro paragraph.\n\n## Setup\n\nDetails.\n"
    doc = Document.parse(source)
    assert len(doc.children) == 1
    assert doc.render() == source


@given(source=st.text(alphabet=st.sampled_from(_MD_ADV_CHARS), max_size=80))
def test_document_parse_adversarial_lf_text_never_crashes(source: str) -> None:
    """Adversarial LF Markdown text always parses and round-trips losslessly."""
    doc = Document.parse(source)
    target(float(len(doc.children)), label="adv_section_count")
    assert doc.render() == source


_LINK_TOKEN_STRATEGY = st.lists(
    st.one_of(
        st.sampled_from(
            (
                "[label](other.md)",
                "[label](other.md#anchor)",
                "![img](pic.png)",
                "[ref][id]",
                "[id]: other.md\n",
                "`code [x](y.md)`",
                "\n",
                " ",
            )
        ),
        st.text(alphabet=st.sampled_from(_MD_ADV_CHARS), max_size=12),
    ),
    max_size=10,
).map("".join)


@given(source=_LINK_TOKEN_STRATEGY)
def test_scan_links_bounds_never_crash(source: str) -> None:
    """Source-ordered destinations reconstruct the exact token and its line."""
    links = scan_links(source)
    event("links:found" if links else "links:none")
    target(float(len(links)), label="link_count")
    previous_end = 0
    for link in links:
        assert previous_end <= link.start <= link.end <= len(source)
        assert source[link.start : link.end] == link.raw_token
        assert link.spelling + link.query + link.fragment == link.target
        assert link.line == source.count("\n", 0, link.start) + 1
        previous_end = link.end


@st.composite
def _v4a_candidate(draw: st.DrawFn) -> str:
    if draw(st.booleans()):
        return draw(st.text(max_size=120))
    heading = draw(PLAIN_WORD)
    old = draw(PLAIN_WORD)
    new = draw(PLAIN_WORD)
    return f"@@ # {heading}\n-{old}\n+{new}\n"


@given(raw=_v4a_candidate())
def test_v4a_parse_arbitrary_input_typed_errors(raw: str) -> None:
    """Arbitrary V4A patch strings either produce updates or raise INVALID_OPERATION."""
    target_path = VfsPath.parse("guide.md")
    parsed = None
    error_code: InputErrorCode | None = None
    try:
        parsed = parse_v4a(target_path, raw)
    except InputError as exc:
        error_code = exc.code
    if error_code is not None:
        event("v4a:invalid")
        assert error_code is InputErrorCode.INVALID_OPERATION
        return
    event("v4a:parsed")
    assert parsed is not None
    assert len(parsed.hunks) >= 1
