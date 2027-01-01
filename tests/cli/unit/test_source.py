"""Language hints on strings transformed by query selectors."""

import pytest

from mdrefit.source import SourceString


@pytest.mark.parametrize("value", ["", "a,b"])
def test_source_retains_plain_string_semantics(value: str) -> None:
    source = SourceString(value, "py")
    assert source == value
    assert hash(source) == hash(value)
    assert {value: 1}[source] == 1
    for result in (
        source + "",
        "" + source,
        source[:],
        source.translate({}),
        *source.split(","),
    ):
        assert isinstance(result, SourceString)
        assert result.lang == "py"


def test_concatenation_keeps_agreeing_languages_and_drops_conflicts() -> None:
    code = SourceString("x", "py")
    assert (code + SourceString("y", "py")).lang == "py"
    assert (code + SourceString("z", "md")).lang == "text"
    assert (SourceString("z", "md") + code).lang == "text"
    assert (SourceString("") + code).lang == "text"
