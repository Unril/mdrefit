"""Documentation generation, reference checks and executable examples."""

import re


def section(page: str, heading: str) -> str:
    """Include nested headings up to the next peer or parent."""
    level = len(heading.partition(" ")[0])
    body = page.split(f"\n{heading}\n", 1)[1]
    return re.split(rf"\n#{{1,{level}}} ", body, maxsplit=1)[0]
