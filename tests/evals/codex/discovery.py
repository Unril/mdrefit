"""Compare how Codex finds guidance on the same Atlas query tasks."""

from functools import partial
from types import FunctionType

import pytest

from tests.evals.cases import QUERY_CASES
from tests.evals.checks import Evaluate
from tests.evals.codex.runner import Discovery


@pytest.mark.parametrize("case", QUERY_CASES)
@pytest.mark.parametrize("delivery", ["local", "resource", "automatic"])
def test_discovery(evaluate: Evaluate, case: FunctionType, delivery: Discovery) -> None:
    name = case.__name__.removeprefix("test_")
    case(
        Evaluate(
            f"discovery/{name}/{delivery}",
            evaluate.workspace,
            partial(evaluate.run, discovery=delivery),
        )
    )
