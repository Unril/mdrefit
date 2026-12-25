"""Unit tests for immutable Frontmatter values and YAML 1.2 / TOML parsers."""

import pytest

from mdrefit._compat import freeze
from mdrefit.domain.frontmatter import (
    Frontmatter,
    FrontmatterFormat,
)
from mdrefit.errors import ConflictError, Reason


def test_yaml_data_uses_yaml_12_and_freezes_nested_structures() -> None:
    """YAML 1.2 keeps yes/no/on/off as strings and freezes nested mappings and lists."""
    fm = Frontmatter.create(
        FrontmatterFormat.YAML,
        "country: NO\nflag: yes\nmode: off\ntags:\n  - docs\n  - nested:\n      key: 1\n",
    )
    parsed = fm.data()
    assert isinstance(parsed, frozendict)
    assert parsed["country"] == "NO"
    assert parsed["flag"] == "yes"
    assert parsed["mode"] == "off"
    assert parsed["tags"] == ("docs", freeze({"nested": freeze({"key": 1})}))


def test_yaml_data_rejects_non_mapping_and_unsafe_tags() -> None:
    """Reject scalar/sequence roots and arbitrary Python object tags cleanly."""
    assert Frontmatter.create(FrontmatterFormat.YAML, "- one\n- two\n").data() is None
    assert (
        Frontmatter.create(
            FrontmatterFormat.YAML,
            "bad: !!python/object/apply:os.system ['echo hi']\n",
        ).data()
        is None
    )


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

    with pytest.raises(ConflictError) as exc_info:
        fm.with_interior("title: ok\n---\n# Injected\n")
    assert exc_info.value.reason is Reason.CONSTRAINT


def test_malformed_frontmatter_data_returns_none() -> None:
    """Syntactically invalid interior still edits as raw text while data() returns None."""
    fm = Frontmatter.create(FrontmatterFormat.YAML, "broken: [unclosed\n")
    assert fm.data() is None


@pytest.mark.parametrize("opening", ["--- \n", "---\t\n"])
def test_extract_yaml_accepts_trailing_whitespace_on_opening_fence(
    opening: str,
) -> None:
    """YAML extraction tolerates trailing spaces or tabs on the opening delimiter line."""
    fm, body = Frontmatter.extract(f"{opening}title: hi\n---\nBody\n")
    assert fm is not None
    assert fm.format is FrontmatterFormat.YAML
    assert fm.opening == opening
    assert fm.interior == "title: hi\n"
    assert fm.closing == "---\n"
    assert fm.data() == freeze({"title": "hi"})
    assert body == "Body\n"


@pytest.mark.parametrize("bad_interior", ["title: ok\r\n", "title: ok\r"])
def test_frontmatter_rejects_carriage_returns(bad_interior: str) -> None:
    """Frontmatter enforces LF-only interiors in create() and with_interior()."""
    with pytest.raises(ConflictError) as create_exc:
        Frontmatter.create(FrontmatterFormat.YAML, bad_interior)
    assert create_exc.value.reason is Reason.CONSTRAINT

    fm = Frontmatter.create(FrontmatterFormat.YAML, "title: ok\n")
    with pytest.raises(ConflictError) as update_exc:
        fm.with_interior(bad_interior)
    assert update_exc.value.reason is Reason.CONSTRAINT


@pytest.mark.parametrize("bad_yaml", ['1: one\n"1": str_one\n', "true: yes\n"])
def test_yaml_data_rejects_non_string_keys(bad_yaml: str) -> None:
    """Non-string YAML mapping keys fail structured parsing without colliding."""
    fm = Frontmatter.create(FrontmatterFormat.YAML, bad_yaml)
    assert fm.data() is None


def test_yaml_data_freezes_sets() -> None:
    """YAML !!set values freeze to frozenset."""
    parsed = Frontmatter.create(
        FrontmatterFormat.YAML, "items: !!set\n  ? a\n  ? b\n"
    ).data()
    assert parsed is not None
    assert parsed["items"] == frozenset({"a", "b"})


def test_yaml_data_returns_none_for_cyclic_anchors() -> None:
    """Cyclic YAML anchor graphs fail closed to None instead of raising RecursionError."""
    fm = Frontmatter.create(FrontmatterFormat.YAML, "a: &x\n  - *x\n")
    assert fm.data() is None


def test_frontmatter_parse_accepts_complete_blocks_and_rejects_trailing_text() -> None:
    """Frontmatter.parse strictly validates standalone YAML/TOML blocks with no body."""
    yaml_fm = Frontmatter.parse("---\ntitle: Guide\n---\n")
    assert yaml_fm.format is FrontmatterFormat.YAML
    assert yaml_fm.data() == freeze({"title": "Guide"})

    toml_fm = Frontmatter.parse('+++\ntitle = "Guide"\n+++\n')
    assert toml_fm.format is FrontmatterFormat.TOML
    assert toml_fm.data() == freeze({"title": "Guide"})

    for bad in ("", "title: Guide\n", "---\ntitle: Guide\n---\n# Trailing\n"):
        with pytest.raises(ConflictError) as exc_info:
            Frontmatter.parse(bad)
        assert exc_info.value.reason is Reason.CONSTRAINT


def test_frontmatter_data_stays_stateless_across_repeated_calls() -> None:
    """Frontmatter.data() returns equal frozen mappings across repeated calls."""
    fm = Frontmatter.create(FrontmatterFormat.YAML, "title: Guide\n")
    assert fm.data() == fm.data() == freeze({"title": "Guide"})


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
    for raw in ("--- extra\n---\nBody\n", "+++\nkey = 1\n"):
        assert Frontmatter.extract(raw) == (None, raw)

    # Empty delimiters or non-LF-terminated nonempty interior raise CONSTRAINT.
    with pytest.raises(ConflictError) as delim_err:
        Frontmatter(
            format=FrontmatterFormat.YAML,
            opening="",
            interior="",
            closing="---\n",
        )
    assert delim_err.value.reason is Reason.CONSTRAINT

    with pytest.raises(ConflictError) as nl_err:
        Frontmatter(
            format=FrontmatterFormat.YAML,
            opening="---\n",
            interior="title: no-lf",
            closing="---\n",
        )
    assert nl_err.value.reason is Reason.CONSTRAINT
