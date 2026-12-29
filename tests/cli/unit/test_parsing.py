"""CLI unit tests for parsing."""

from datetime import timedelta

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from mdrefit.cli.inputs import parse_duration, parse_jq_vars
from mdrefit.errors import InputError, InputErrorCode
from tests.assertions import raises_input

_UNIT_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86_400}


@pytest.mark.crosshair
@example(amount=0, unit="s")
@example(amount=1, unit="h")
@example(amount=1, unit="d")
@given(
    amount=st.integers(min_value=0, max_value=10_000),
    unit=st.sampled_from(("s", "m", "h", "d")),
)
def test_parse_duration_roundtrip_and_invalid(amount: int, unit: str) -> None:
    """Valid `<N><unit>` strings parse to exact timedeltas and negative inputs fail."""
    parsed = parse_duration(f"{amount}{unit}")
    assert parsed == timedelta(seconds=amount * _UNIT_SECONDS[unit])
    if amount > 0:
        with raises_input(InputErrorCode.INVALID_OPERATION):
            parse_duration(f"-{amount}{unit}")


@example(raw="9" * 5000 + "s")
@example(raw="9999999999999999999d")
@example(raw="-1s")
@example(raw="5w")
@given(raw=st.text(max_size=30))
def test_parse_duration_arbitrary_and_overflow_typed(raw: str) -> None:
    """Arbitrary or overflowing durations return a non-negative timedelta or INVALID_OPERATION."""
    try:
        parsed = parse_duration(raw)
    except InputError as exc:
        code = exc.code
    else:
        assert parsed >= timedelta(0)
        return
    assert code is InputErrorCode.INVALID_OPERATION


def test_parse_jq_vars() -> None:
    assert parse_jq_vars((), ()) is None
    assert parse_jq_vars((("k", "val"),), (("n", "42"),)) == {"k": "val", "n": 42}


def test_parse_jq_vars_rejects_malformed_json() -> None:
    with raises_input(InputErrorCode.INVALID_QUERY):
        parse_jq_vars((), (("n", "{bad"),))
