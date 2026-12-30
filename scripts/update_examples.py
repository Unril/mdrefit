"""Refresh documented command outputs only after all Atlas workflows pass."""

import os
import shutil
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest.mock import patch

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, LiteralScalarString

from tests.cli.examples import CATALOGUE, replay
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import WorkflowCatalogue, WorkflowStep

ATLAS = Path(__file__).resolve().parents[1] / "tests/fixtures/workspace"


def _record_streams(step: WorkflowStep, stdout: str, stderr: str) -> None:
    """Leave matching scalars untouched so YAML aliases and quoting survive."""
    if stdout != step["stdout"]:
        step["stdout"] = (
            LiteralScalarString(stdout) if stdout else DoubleQuotedScalarString("")
        )
    if stderr != step.get("stderr", ""):
        if stderr:
            step["stderr"] = LiteralScalarString(stderr)
        else:
            del step["stderr"]


def refresh(path: Path) -> None:
    """Keep authored notes, exit codes and expected workspace transitions intact."""
    if not __debug__:
        raise RuntimeError("The workflow checks require Python assertions.")
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    source = path.read_text(encoding="utf-8")
    catalogue: WorkflowCatalogue = yaml.load(source)
    for name, workflow in catalogue["examples"].items():
        with (
            TemporaryDirectory() as temp,
            patch.dict(os.environ, MDREFIT_STATE_DIR=str(Path(temp) / "state")),
        ):
            cli = DiskCli(shutil.copytree(ATLAS, Path(temp) / "atlas"))
            for step, stdout, stderr in replay(name, workflow, cli):
                _record_streams(step, stdout, stderr)

    output = StringIO()
    yaml.dump(catalogue, output)
    if output.getvalue() != source:
        if path.read_text(encoding="utf-8") != source:
            raise RuntimeError(f"{path} changed during replay. Review it and retry.")
        path.write_text(output.getvalue(), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    refresh(CATALOGUE)
