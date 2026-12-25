"""Generate the GitHub CLI reference from the same app that renders terminal help."""

import argparse
import re
from pathlib import Path

from mdrefit.cli import app

REFERENCE = Path(__file__).resolve().parents[1] / "dev-docs" / "cli-reference.md"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail if the reference is stale."
    )
    args = parser.parse_args()
    # Match the repository's Markdown list and emphasis style without requiring Node in CI.
    markdown = app.generate_docs()
    markdown = re.sub(r"\n    [*-] ", "\n  - ", markdown)
    markdown = markdown.replace("\n* ", "\n- ")
    markdown = re.sub(r"\*(\[(?:choices|default): [^\n\]]+\])\*", r"_\1_", markdown)
    text = (
        "<!-- Generated from src/mdrefit/cli/commands.py by just cli-docs. -->\n\n"
        + markdown
    )
    text += "\nSee [CLI results](../README.md#cli-results) for output streams and exit codes.\n"
    if args.check:
        if not REFERENCE.is_file() or REFERENCE.read_text(encoding="utf-8") != text:
            raise SystemExit(
                "dev-docs/cli-reference.md is missing or stale. Run 'just cli-docs'."
            )
    else:
        REFERENCE.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
