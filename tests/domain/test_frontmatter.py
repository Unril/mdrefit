"""Unit tests for immutable Frontmatter values and YAML 1.2 / TOML parsers."""

import pytest

from mdrefit._compat import freeze
from mdrefit.domain.frontmatter import (
    Frontmatter,
    FrontmatterFormat,
)
from mdrefit.errors import Reason
from tests.assertions import raises_conflict


@pytest.mark.parametrize("suffix", ["", "\nBody"])
def test_extract_preserves_leading_text_after_file_decoding(suffix: str) -> None:
    source = "\ufeff---\ntitle: Guide\n---" + suffix
    assert Frontmatter.extract(source) == (None, source)


@pytest.mark.parametrize(
    ("fmt", "base", "donor", "expected"),
    [
        (
            FrontmatterFormat.YAML,
            'title: # keep\n  "old"\n',
            'title: "new"\n',
            'title: "new" # keep\n',
        ),
        (
            FrontmatterFormat.YAML,
            "title: # keep\nother: 1\n",
            "title: new\n",
            "title: new # keep\nother: 1\n",
        ),
        (
            FrontmatterFormat.YAML,
            "title: # keep\n  old\n",
            "title:\n  new\n",
            "title: # keep\n  new\n",
        ),
        (
            FrontmatterFormat.YAML,
            "a: old\n",
            "a: &x#1 |\n  hello\n",
            "a: &x#1 |\n  hello\n",
        ),
        (
            FrontmatterFormat.YAML,
            "# No settings yet\n",
            "added: 42\n",
            "# No settings yet\nadded: 42\n",
        ),
        (
            FrontmatterFormat.YAML,
            "# Keep\ntitle: old # inline\nprivate: 'yes'\n",
            "title: longer\nnew: null\n",
            "# Keep\ntitle: longer # inline\nprivate: 'yes'\nnew: null\n",
        ),
        (
            FrontmatterFormat.TOML,
            '# Keep\ntitle = "old" # inline\n[meta]\nx = 1\n',
            'title = "longer"\n[meta]\ny = 2\n',
            '# Keep\ntitle = "longer" # inline\n[meta]\ny = 2\n',
        ),
    ],
)
def test_merge_preserves_receiver_comments_and_replaces_keys(
    fmt: FrontmatterFormat,
    base: str,
    donor: str,
    expected: str,
) -> None:
    merged = Frontmatter.create(fmt, donor).merge_into(Frontmatter.create(fmt, base))
    assert merged.block.interior == expected


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ('title:\n  "old" # keep\n', "title: new # keep\n"),
        ("title: # keep\n  old\n", "title: new # keep\n"),
        ("title: # key\n  old # value\n", "title: # key\n  new # value\n"),
    ],
)
def test_yaml_next_line_scalar_comments_survive_merge_and_undo(
    before: str, expected: str
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, before)
    merged = base.with_interior("title: new\n").merge_into(base)
    assert merged.block.interior == expected
    live = merged.block.with_interior(expected + "other: 1\n")
    restored = live.restore_keys(reviewed=merged.block, original=base, keys=merged.keys)
    assert restored.interior == before + "other: 1\n"


@pytest.mark.parametrize(
    "incoming", ["title:\n  new", "title: |\n  new", "title:\n  nested: new"]
)
def test_yaml_restore_preserves_both_comments_after_multiline_merge(
    incoming: str,
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, "title: # key\n  old # value")
    merged = base.with_interior(incoming).merge_into(base)
    assert "# key" in merged.block.interior
    assert "# value" in merged.block.interior
    live = merged.block.with_interior(merged.block.interior + "other: 1\n")
    restored = live.restore_keys(reviewed=merged.block, original=base, keys=merged.keys)
    assert restored.interior == base.interior + "other: 1\n"


def test_yaml_data_uses_yaml_12_and_freezes_nested_structures() -> None:
    """YAML 1.2 keeps yes/no/on/off as strings and freezes nested mappings and lists."""
    fm = Frontmatter.create(
        FrontmatterFormat.YAML,
        "country: NO\nflag: yes\nmode: off\ntags:\n  - docs\n  - nested:\n      key: 1\n"
        "pairs: !!pairs [{steps: [build, test]}]\n",
    )
    parsed = fm.data()
    assert isinstance(parsed, frozendict)
    assert parsed["country"] == "NO"
    assert parsed["flag"] == "yes"
    assert parsed["mode"] == "off"
    assert parsed["tags"] == ("docs", freeze({"nested": freeze({"key": 1})}))
    assert parsed["pairs"] == (("steps", ("build", "test")),)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("- one\n- two\n", id="sequence-root"),
        pytest.param("null\n", id="explicit-null-root"),
        pytest.param(
            "bad: !!python/object/apply:os.system ['echo hi']\n", id="unsafe-tag"
        ),
        pytest.param("broken: [unclosed\n", id="invalid-syntax"),
        pytest.param("a: &x\n  - *x\n", id="cyclic-anchor"),
        pytest.param('1: one\n"1": str_one\n', id="key-collision"),
        pytest.param("true: yes\n", id="boolean-key"),
    ],
)
def test_unreadable_yaml_remains_editable_as_text(source: str) -> None:
    fm = Frontmatter.create(FrontmatterFormat.YAML, source)
    assert fm.data() is None
    assert fm.interior == source


def test_toml_data_decodes_and_freezes_nested_tables() -> None:
    """TOML frontmatter decodes via stdlib tomllib and freezes nested tables and arrays."""
    fm = Frontmatter.create(
        FrontmatterFormat.TOML,
        'title = "Guide"\ntags = ["a", "b"]\n[meta]\nstatus = "draft"\n',
    )
    parsed = fm.data()
    assert isinstance(parsed, frozendict)
    assert parsed["title"] == "Guide"
    assert parsed["tags"] == ("a", "b")
    assert parsed["meta"] == freeze({"status": "draft"})


def test_extract_yaml_and_toml_preserves_delimiters_and_body() -> None:
    """Extract splits leading YAML (`---`/`...`) and TOML (`+++`) without altering body."""
    yaml_fm, yaml_body = Frontmatter.extract("---\ntitle: Guide\n...\n# Guide\n")
    assert yaml_fm is not None
    assert yaml_fm.format is FrontmatterFormat.YAML
    assert yaml_fm.opening == "---\n"
    assert yaml_fm.interior == "title: Guide\n"
    assert yaml_fm.closing == "...\n"
    assert yaml_fm.render() == "---\ntitle: Guide\n...\n"
    assert yaml_fm.data() == freeze({"title": "Guide"})
    assert yaml_body == "# Guide\n"

    toml_fm, toml_body = Frontmatter.extract('+++\ntitle = "Guide"\n+++\n\nBody.\n')
    assert toml_fm is not None
    assert toml_fm.format is FrontmatterFormat.TOML
    assert toml_fm.data() == freeze({"title": "Guide"})
    assert toml_body == "\nBody.\n"


def test_with_interior_normalizes_lf_and_rejects_premature_closure() -> None:
    """with_interior keeps original delimiters, adds trailing LF, and blocks fence injection."""
    fm = Frontmatter.create(FrontmatterFormat.YAML, "# comment\nstatus: draft")
    assert fm.render() == "---\n# comment\nstatus: draft\n---\n"

    updated = fm.with_interior("# comment\nstatus: published")
    assert updated.render() == "---\n# comment\nstatus: published\n---\n"

    with raises_conflict(Reason.CONSTRAINT):
        fm.with_interior("title: ok\n---\n# Injected\n")


@pytest.mark.parametrize(
    ("opening", "closing"),
    [("--- \n", "---\n"), ("---\t\n", "---\n"), ("----\n", "----- \n")],
)
def test_extract_yaml_preserves_fence_width_and_whitespace(
    opening: str,
    closing: str,
) -> None:
    fm, body = Frontmatter.extract(f"{opening}title: hi\n{closing}Body\n")
    assert fm is not None
    assert fm.format is FrontmatterFormat.YAML
    assert fm.opening == opening
    assert fm.interior == "title: hi\n"
    assert fm.closing == closing
    assert fm.data() == freeze({"title": "hi"})
    assert body == "Body\n"


@pytest.mark.parametrize(
    ("block", "body"),
    [
        ("----\n---\ntitle: [\n...\t", ""),
        ("+++ \nkey = [\n+++\t\n", "\n# Body\n+++\n"),
    ],
)
def test_leading_preserves_malformed_metadata_through_first_closing_fence(
    block: str, body: str
) -> None:
    source = block + body
    frontmatter = Frontmatter.leading(source)
    assert frontmatter is not None
    assert frontmatter.render() == block
    assert Frontmatter.extract(source) == (frontmatter, body)


@pytest.mark.parametrize("bad_interior", ["title: ok\r\n", "title: ok\r"])
def test_frontmatter_rejects_carriage_returns(bad_interior: str) -> None:
    """Frontmatter enforces LF-only interiors in create() and with_interior()."""
    with raises_conflict(Reason.CONSTRAINT):
        Frontmatter.create(FrontmatterFormat.YAML, bad_interior)

    fm = Frontmatter.create(FrontmatterFormat.YAML, "title: ok\n")
    with raises_conflict(Reason.CONSTRAINT):
        fm.with_interior(bad_interior)


def test_yaml_data_freezes_sets() -> None:
    """YAML !!set values freeze to frozenset."""
    parsed = Frontmatter.create(
        FrontmatterFormat.YAML, "items: !!set\n  ? a\n  ? b\n"
    ).data()
    assert parsed is not None
    assert parsed["items"] == frozenset({"a", "b"})


def test_frontmatter_parse_accepts_complete_blocks_and_rejects_trailing_text() -> None:
    """Frontmatter.parse strictly validates standalone YAML/TOML blocks with no body."""
    yaml_fm = Frontmatter.parse("---\ntitle: Guide\n---\n")
    assert yaml_fm.format is FrontmatterFormat.YAML
    assert yaml_fm.data() == freeze({"title": "Guide"})

    toml_fm = Frontmatter.parse('+++\ntitle = "Guide"\n+++\n')
    assert toml_fm.format is FrontmatterFormat.TOML
    assert toml_fm.data() == freeze({"title": "Guide"})

    for bad in ("", "title: Guide\n", "---\ntitle: Guide\n---\n# Trailing\n"):
        with raises_conflict(Reason.CONSTRAINT):
            Frontmatter.parse(bad)


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\f", "\v"])
def test_frontmatter_extract_ignores_non_lf_line_breaks(sep: str) -> None:
    """F01: Unicode/control line breaks do not split closing fences or raise ConflictError."""
    unclosed = f"---\ntitle: a{sep}---\nbody\n"
    assert Frontmatter.extract(unclosed) == (None, unclosed)

    closed, body = Frontmatter.extract(f"---\ntitle: a{sep}b\n---\nbody\n")
    assert closed is not None
    assert closed.interior == f"title: a{sep}b\n"
    assert body == "body\n"


def test_frontmatter_empty_invalid_toml_and_delimiter_guards() -> None:
    """Cover empty YAML data(), invalid TOML, malformed delimiters, and direct constructor guards."""
    empty_fm, body = Frontmatter.extract("---\n---\nBody\n")
    assert empty_fm is not None
    assert empty_fm.data() == freeze({})
    assert body == "Body\n"

    bad_toml = Frontmatter.create(FrontmatterFormat.TOML, "key = [\n")
    assert bad_toml.data() is None

    # Malformed YAML/TOML opening lines and unclosed blocks return None cleanly.
    for raw in (
        "--- extra\n---\nBody\n",
        "+++\nkey = 1\n",
        "----\n---\n",
        "++++\n+++\n",
        "+++\n++++\n",
    ):
        assert Frontmatter.extract(raw) == (None, raw)

    # Empty delimiters or non-LF-terminated nonempty interior raise CONSTRAINT.
    with raises_conflict(Reason.CONSTRAINT):
        Frontmatter(
            format=FrontmatterFormat.YAML,
            opening="",
            interior="",
            closing="---\n",
        )

    with raises_conflict(Reason.CONSTRAINT):
        Frontmatter(
            format=FrontmatterFormat.YAML,
            opening="---\n",
            interior="title: no-lf",
            closing="---\n",
        )


@pytest.mark.parametrize(
    ("incoming", "expected"),
    [
        ("<<: {a: 2, b: 3}\n", {"a": 2, "b": 3, "c": 9}),
        ("<<: &m {a: 2}\n", {"a": 2, "c": 9}),
        ("<<: [{a: 1}, {b: 2}]\n", {"a": 1, "b": 2, "c": 9}),
    ],
)
def test_yaml_inline_merge_keys_override_and_extend_the_receiver(
    incoming: str,
    expected: dict[str, int],
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, "a: 1\nc: 9\n")
    donor = Frontmatter.create(FrontmatterFormat.YAML, incoming)
    merged = donor.merge_into(base)
    assert merged.block.data() == expected


def test_yaml_flow_implicit_null_stays_valid_on_update() -> None:
    """Updating a neighbor key in `{a: , b: 1}` preserves valid YAML null for `a`."""
    base = Frontmatter.create(FrontmatterFormat.YAML, "{a: , b: 1}\n")
    donor = Frontmatter.create(FrontmatterFormat.YAML, "b: 2\n")
    merged = donor.merge_into(base)
    data = merged.block.data()
    assert data is not None
    assert data["a"] is None
    assert data["b"] == 2


@pytest.mark.parametrize(
    ("before", "incoming", "expected"),
    [
        ("title: old # keep\n", "title: longer\n", "title: longer # keep\n"),
        ("? title\n: old\n", "title: new\n", "? title\n: new\n"),
        ("title: old # keep\n", '{"title":"new"}\n', 'title: "new" # keep\n'),
        (
            "title: old # keep\n",
            "title: |\n  First line\n  Second line\n",
            "title: | # keep\n  First line\n  Second line\n",
        ),
        (
            "title: >- # keep\n  Old title\n",
            "title: new\n",
            "title: new # keep\n",
        ),
        (
            "child:\n  old: value\n",
            "child:\n  nested:\n    new: true\n",
            "child:\n  nested:\n    new: true\n",
        ),
        ("child: {}\n", "child: {active: true}\n", "child: {active: true}\n"),
        (
            "child: &orig # keep\n  x: 1\n",
            "child: &new # donor\n  x: 2\n",
            "child: &new # keep\n  x: 2\n",
        ),
        (
            "child: !!map # keep\n  x: 1\n",
            "child: !!map # donor\n  x: 2\n",
            "child: !!map # keep\n  x: 2\n",
        ),
        (
            "child:\n  old: value\n\n# About the next key\n",
            "child: current\n",
            "child: current\n\n# About the next key\n",
        ),
        ("", "added: 42 # keep this\n# separate\n", "added: 42 # keep this\n"),
    ],
)
def test_shallow_yaml_merge_keeps_unrelated_source_bytes(
    before: str, incoming: str, expected: str
) -> None:
    keep = "unrelated:    [1,  2] # keep\n# on its own\n'quoted':   \"value\"\n"
    base = Frontmatter.create(FrontmatterFormat.YAML, before + keep)
    donor = Frontmatter.create(FrontmatterFormat.YAML, incoming)
    assert donor.merge_into(base).block.interior == (
        expected + keep if before else keep + expected
    )


@pytest.mark.parametrize(
    "summary",
    [
        "summary: |+\n  First paragraph.\n\n",
        "summary: >+\n  First paragraph.\n\n",
        "summary:\n  sections:\n    - |+\n      First paragraph.\n\n",
    ],
    ids=["literal", "folded", "nested-list"],
)
def test_merge_keeps_significant_blank_lines_at_the_end_of_a_yaml_scalar(
    summary: str,
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, "owner: ops\n")
    donor = Frontmatter.create(FrontmatterFormat.YAML, summary + "status: draft\n")
    merged = donor.merge_into(base).block
    assert merged.interior == "owner: ops\n" + summary + "status: draft\n"


@pytest.mark.parametrize(
    "edited",
    ["  status: ready # independent\n", "{status: ready, # independent\n}\n"],
    ids=["indented", "flow"],
)
def test_undo_rejects_losing_a_comment_inside_an_adopted_yaml_mapping(
    edited: str,
) -> None:
    reviewed = Frontmatter.create(FrontmatterFormat.YAML, "status: ready\n")
    with raises_conflict(Reason.MODIFIED, match="comment"):
        reviewed.with_interior(edited).restore_keys(
            reviewed=reviewed, original=None, keys=("status",)
        )


@pytest.mark.parametrize(
    ("fmt", "old", "new"),
    [
        (FrontmatterFormat.YAML, "color: red", 'color: "#123"'),
        (FrontmatterFormat.TOML, 'color = "red"', 'color = "#123"'),
        (FrontmatterFormat.TOML, 'color = ["red"]', 'color = ["#123"]'),
    ],
)
def test_undo_keeps_a_new_comment_after_a_quoted_hash(
    fmt: FrontmatterFormat, old: str, new: str
) -> None:
    original = Frontmatter.create(fmt, old)
    reviewed = original.with_interior(new)
    live = reviewed.with_interior(new + " # keep")
    assert (
        live.restore_keys(
            reviewed=reviewed, original=original, keys=("color",)
        ).interior
        == old + " # keep\n"
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('colors = [["#123", "#456"]]', 'colors = [["#123", # brand\n "#456"]]'),
        ('[[colors]]\nhex = "#123"', '[[colors]]\nhex = "#123" # brand'),
        ('[[colors]]\nhex = "#123"', '[[colors]] # brand\nhex = "#123"'),
    ],
    ids=["nested-array", "array-of-tables", "table-header"],
)
def test_undo_protects_comments_inside_toml_arrays(before: str, after: str) -> None:
    reviewed = Frontmatter.create(FrontmatterFormat.TOML, before)
    live = reviewed.with_interior(after)
    with raises_conflict(Reason.MODIFIED, match="comment"):
        live.restore_keys(reviewed=reviewed, original=None, keys=("colors",))


@pytest.mark.parametrize(
    ("fmt", "owner", "status"),
    [
        (FrontmatterFormat.YAML, "owner: ops", "status: ready"),
        (FrontmatterFormat.TOML, 'owner = "ops"', 'status = "ready"'),
    ],
)
@pytest.mark.parametrize("retain_first", [False, True], ids=["moved", "copied"])
def test_undo_protects_comments_moved_or_copied_to_an_added_key(
    fmt: FrontmatterFormat, owner: str, status: str, retain_first: bool
) -> None:
    original = Frontmatter.create(fmt, owner + " # keep")
    reviewed = original.with_interior(original.interior + status)
    first = original.interior if retain_first else owner + "\n"
    live = reviewed.with_interior(first + status + " # keep")
    with raises_conflict(Reason.MODIFIED, match="comment"):
        live.restore_keys(reviewed=reviewed, original=original, keys=("status",))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("status: ready", "status: ready\n# independent"),
        ("{status: ready}", "{status: ready} # independent"),
    ],
)
def test_removing_an_adopted_key_keeps_standalone_yaml_comments(
    before: str, after: str
) -> None:
    reviewed = Frontmatter.create(FrontmatterFormat.YAML, before)
    restored = reviewed.with_interior(after).restore_keys(
        reviewed=reviewed, original=None, keys=("status",)
    )
    assert restored.interior.strip() == "# independent"


@pytest.mark.parametrize("header", ["", "[build]\n"])
def test_undo_protects_reformatted_toml_arrays_only_in_affected_keys(
    header: str,
) -> None:
    original = Frontmatter.create(
        FrontmatterFormat.TOML, "other = [1, 2]\n" + header + "tags = [0]"
    )
    reviewed = original.with_interior(original.interior.replace("[0]", "[3, 4]"))
    keys = ("build" if header else "tags",)
    edited = reviewed.with_interior(reviewed.interior.replace("[3, 4]", "[3,   4]"))
    with raises_conflict(Reason.MODIFIED, match=keys[0]):
        edited.restore_keys(reviewed=reviewed, original=original, keys=keys)
    unrelated = reviewed.with_interior(reviewed.interior.replace("[1, 2]", "[1,   2]"))
    restored = unrelated.restore_keys(reviewed=reviewed, original=original, keys=keys)
    assert restored.interior == original.interior.replace("[1, 2]", "[1,   2]")


@pytest.mark.parametrize("indent", ["", "  "], ids=["unindented", "nested"])
def test_undo_protects_a_nested_comment_after_an_existing_inline_comment(
    indent: str,
) -> None:
    reviewed = Frontmatter.create(
        FrontmatterFormat.YAML, "options:\n  x: 1 # inline\n  y: 2"
    )
    live = reviewed.with_interior(
        f"options:\n  x: 1 # inline\n{indent}# independent\n  y: 2"
    )
    with raises_conflict(Reason.MODIFIED, match="options"):
        live.restore_keys(reviewed=reviewed, original=None, keys=("options",))


@pytest.mark.parametrize(
    "inherited",
    [
        "<<: {owner: ops}\n",
        "options:\n  <<: {}\n",
        "options: &options\n  retries: 3\n  <<: *options\n",
    ],
)
def test_yaml_merge_preserves_the_unexpanded_source_of_inherited_keys(
    inherited: str,
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, inherited + "status: live")
    donor = Frontmatter.create(FrontmatterFormat.YAML, "status: new")
    assert donor.merge_into(base).block.interior == inherited + "status: new\n"


def test_yaml_merge_rejects_cyclic_aliases_before_finding_source_ranges() -> None:
    cyclic = Frontmatter.create(FrontmatterFormat.YAML, "items: &items\n  - *items")
    with raises_conflict(Reason.CONSTRAINT):
        cyclic.merge_into(Frontmatter.create(FrontmatterFormat.YAML, "owner: ops"))


def test_merge_reports_overwrites_in_donor_order_and_preserves_a_toml_nan() -> None:
    base = Frontmatter.create(FrontmatterFormat.TOML, "limit = nan\nb = 1\na = 2\n")
    donor = Frontmatter.create(FrontmatterFormat.TOML, "a = 3\nc = 4\nb = 5\n")
    merged = donor.merge_into(base)
    assert merged.overwritten == ("a", "b")
    assert merged.block.interior == "limit = nan\nb = 5\na = 3\nc = 4\n"


def test_yaml_merge_ignores_colon_in_comment_before_explicit_value_colon() -> None:
    base = Frontmatter.create(
        FrontmatterFormat.YAML, "? foo # note: bar\n: old\nother: 1\n"
    )
    donor = Frontmatter.create(FrontmatterFormat.YAML, "foo: new\n")
    merged = donor.merge_into(base)
    assert merged.block.interior == "? foo # note: bar\n: new\nother: 1\n"
    assert merged.block.data() == freeze({"foo": "new", "other": 1})


@pytest.mark.parametrize(
    ("base_text", "donor_text", "expected_data"),
    [
        pytest.param(
            "# keep\nanchor_key: &a\n  nested: 1\nother:\n  ref: *a\nkeep: 2 # inline\n",
            "anchor_key: replaced\n",
            {"anchor_key": "replaced", "other": {"ref": {"nested": 1}}, "keep": 2},
            id="nested-alias-to-overwritten-anchor",
        ),
        pytest.param(
            "a: &k foo\n*k : 2\n",
            "a: updated\n",
            {"a": "updated", "foo": 2},
            id="aliased-top-level-key",
        ),
        pytest.param(
            "a: &x\n  v: 1\nb:\n  left: *x\n  right: *x\n",
            "a: 2\n",
            {"a": 2, "b": {"left": {"v": 1}, "right": {"v": 1}}},
            id="shared-diamond-alias",
        ),
    ],
)
def test_yaml_merge_preserves_nested_and_shared_aliases_when_anchor_changes(
    base_text: str, donor_text: str, expected_data: dict[str, object]
) -> None:
    base = Frontmatter.create(FrontmatterFormat.YAML, base_text)
    donor = Frontmatter.create(FrontmatterFormat.YAML, donor_text)
    merged = donor.merge_into(base)
    assert merged.block.data() == freeze(expected_data)
    if "# keep" in base_text:
        assert "# keep" in merged.block.interior
        assert "# inline" in merged.block.interior
