"""Language hints on strings transformed by query selectors."""

import pytest

from mdrefit.source import SourceString


@pytest.mark.parametrize(
    ("value", "expected_parts"),
    [("a,b", ["a", "b"]), ("x = 1,y = 2", ["x = 1", "y = 2"])],
)
def test_source_retains_plain_string_semantics(
    value: str, expected_parts: list[str]
) -> None:
    source = SourceString(value, "py")
    table = str.maketrans("a=", "A:")
    assert source == value
    assert hash(source) == hash(value)
    assert {value: 1}[source] == 1
    for result, expected in (
        (source + "!", value + "!"),
        ("#" + source, "#" + value),
        (source[1:], value[1:]),
        (source.translate(table), value.translate(table)),
        *zip(source.split(","), expected_parts, strict=True),
    ):
        assert isinstance(result, SourceString)
        assert result.lang == "py"
        assert result == expected


def test_concatenation_keeps_agreeing_languages_and_drops_conflicts() -> None:
    code = SourceString("x", "py")
    assert (code + SourceString("y", "py")).lang == "py"
    assert (code + SourceString("z", "md")).lang == "text"
    assert (SourceString("z", "md") + code).lang == "text"
    assert (SourceString("") + code).lang == "text"
