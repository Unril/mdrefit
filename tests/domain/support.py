"""Shared inputs for domain tests and benchmarks."""

from dataclasses import replace

from mdrefit.domain.frontmatter import Frontmatter
from mdrefit.domain.links import Link, LinkScan
from mdrefit.domain.markdown import LineNumber, ParsedSource


def scan_links(text: str) -> tuple[Link, ...]:
    """Report body links in the coordinates of the complete YAML or TOML fixture."""
    frontmatter, body = Frontmatter.extract(text)
    links = LinkScan(ParsedSource.from_body(body)).links
    if frontmatter is None:
        return links
    char_shift = frontmatter.end
    line_shift = frontmatter.line_count
    return tuple(
        replace(link.shifted(char_shift), line=LineNumber(link.line + line_shift))
        for link in links
    )
