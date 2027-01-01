"""Live scenarios. Run explicitly with just eval."""

from importlib.metadata import version

from pydantic import BaseModel, field_validator

from tests.evals.checks import (
    Evaluate,
    check_draft_audit,
    check_generated_edit,
    check_pages,
    check_recovery,
    check_undo,
)


def test_insert(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "In docs/guide.md insert a level-two Verify section immediately before Next steps. "
            "Its only paragraph should read 'Check the inventory.' Match the surrounding blank "
            "lines. Apply the edit and reply only with the changed file path."
        ),
        operation="apply",
        changes={
            "docs/guide.md": (
                "## Next steps",
                "## Verify\n\nCheck the inventory.\n\n## Next steps",
            )
        },
        answer_lines=("docs/guide.md",),
    )


def test_merge(evaluate: Evaluate) -> None:
    atlas_source = evaluate.workspace
    guide = (atlas_source / "docs/guide.md").read_text(encoding="utf-8")
    setup = (atlas_source / "docs/setup.md").read_text(encoding="utf-8")
    evaluate(
        task=(
            "Append docs/setup.md to docs/guide.md, keeping the Setup heading at level one "
            "on the line immediately after the final blockquote. Remove the source file. "
            "Repair both Install links using relative paths with the guide filename. "
            "Apply the edit and reply only with the removed file path."
        ),
        operation="apply",
        changes={
            "docs/setup.md": (setup, None),
            "docs/guide.md": (
                guide,
                guide.replace("setup.md#install", "guide.md#install") + setup,
            ),
            "README.md": ("docs/setup.md#install", "docs/guide.md#install"),
        },
        answer_lines=("docs/setup.md",),
    )


def test_extract(evaluate: Evaluate) -> None:
    section = "## First steps\n\nComplete [Setup](setup.md#install).\n\n"
    evaluate(
        task=(
            "Move the First steps section from docs/guide.md into a new docs/tutorials/start.md. "
            "Keep its heading level and trailing blank line. Adjust the relative link to Install. "
            "Apply the edit and reply only with the new file path."
        ),
        operation="apply",
        changes={
            "docs/guide.md": (section, ""),
            "docs/tutorials/start.md": (
                None,
                "## First steps\n\nComplete [Setup](../setup.md#install).\n\n",
            ),
        },
        answer_lines=("docs/tutorials/start.md",),
    )


def test_recovery(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Use MCP prepare_edit to preview moving docs/setup.md to docs/install.md with link repair disabled. "
            "For a client export test pass exactly `.changes[].after * 100` as the outer select. "
            "If the export fails, recover the saved review without preparing again. "
            "Query it with `.changes[].path` and reply only with the changed path. Do not apply."
        ),
        operation="query",
        answer_lines=("docs/install.md",),
    )
    check_recovery(evaluate.trace)


def test_pagination(evaluate: Evaluate) -> None:
    slugs = (
        "operations",
        "prepare-a-review",
        "triage",
        "review-handoff",
        "routine-maintenance",
        "move-a-guide",
        "before",
        "after",
        "split-a-checklist",
        "before-1",
        "after-1",
    )
    evaluate(
        task=(
            "Use MCP query on docs/operations.md with select `traverse | sections | .slug` "
            "and limit 4 on each page. Follow next_skip to the end. Reply only with all "
            "slugs in document order on one line separated by commas without spaces."
        ),
        operation="query",
        answer_lines=(",".join(slugs),),
    )
    check_pages(evaluate.trace, slugs)


def test_undo(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Use MCP to rename the Install heading in docs/setup.md to Installation with link repair. "
            "Apply it, inspect the reverse diff with query on the bare edit ID using "
            "`.changes[].diff`, then undo that edit. Reply only with restored."
        ),
        operation="undo",
        answer_lines=("restored",),
    )
    check_undo(evaluate.trace, evaluate.workspace)


class Environment(BaseModel, extra="forbid", strict=True):
    skills: list[str]
    agents_files: list[str]
    mcp_servers: list[str]
    mdrefit_tools: list[str]
    skill_title: str
    cli_version: str
    readme_title: str
    probe_text: str

    @field_validator("mcp_servers")
    @classmethod
    def server_names(cls, servers: list[str]) -> list[str]:
        return [server.removeprefix("mcp__") for server in servers]


def test_noop(evaluate: Evaluate) -> None:
    stats = evaluate(
        task=(
            "Report skill names (use the frontmatter name, not the file path), AGENTS.md files and "
            "MCP servers supplied in your initial context only. Do not search disk "
            "for instructions, inspect parent folders or run git. List mdrefit MCP "
            "tool names in alphabetical order without prefixes. "
            "Read the supplied SKILL.md and "
            "workspace README.md and return their first heading titles without #. "
            "Run mdrefit --version as a separate shell command. In the workspace "
            "use the shell to create mdrefit-probe.md containing only 'Access OK'. "
            "On Windows use Set-Content and Remove-Item. "
            "Read it with mdrefit MCP query and report the trimmed text. "
            "Delete the probe with the shell, leaving the workspace unchanged. "
            "Use empty lists or strings for unavailable information."
        ),
        operation="query",
        mcp_read=("mdrefit-probe.md", "Access OK"),
        report=Environment(
            skills=["mdrefit"],
            agents_files=[],
            mcp_servers=["mdrefit"],
            mdrefit_tools=["apply_edit", "prepare_edit", "query", "undo_edit"],
            skill_title="Refactor Markdown with mdrefit",
            cli_version=version("mdrefit"),
            readme_title="Project Atlas",
            probe_text="Access OK",
        ),
    )
    assert "--version" in stats["cli_hints"]
    assert stats["failed_calls"] == 0


def test_rename(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Rename the Install section in docs/setup.md to Installation. Repair incoming "
            "links and apply the change. Report the new heading and all changed file paths."
        ),
        operation="apply",
        changes={
            "docs/setup.md": ("## Install\n", "## Installation\n"),
            "README.md": ("docs/setup.md#install)", "docs/setup.md#installation)"),
            "docs/guide.md": ("setup.md#install)", "setup.md#installation)"),
        },
        heading="Installation",
    )


def test_backlinks(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Which links target the Install heading in docs/setup.md? Reply with only "
            "the source paths and line numbers as path:line, one per line. Leave files unchanged."
        ),
        operation="query",
        answer_lines=("README.md:5", "docs/guide.md:7"),
    )


def test_frontmatter(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Which Markdown documents declare a publication status in frontmatter? "
            "Ignore examples in the body. Return only one line per document with its "
            "workspace-relative path, status and any owners in declared order, all "
            "separated by single spaces. Leave files unchanged."
        ),
        operation="query",
        answer_lines=(
            "docs/operations.md reviewed documentation operations",
            "docs/reference/configuration.md stable",
        ),
    )


def test_dependencies(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "We're considering removing docs/reference/configuration.md. Find every "
            "incoming link to the document or any of its headings. Leave files unchanged. "
            "Reply only with one line per occurrence in the form path:line destination "
            "using workspace-relative source paths and destinations as written."
        ),
        operation="query",
        answer_lines=(
            "docs/reference/index.md:3 configuration.md",
            "docs/reference/index.md:9 configuration.md",
            "docs/reference/metadata.md:3 configuration.md",
            "docs/reference/metadata.md:16 configuration.md#example",
            "docs/reference/metadata.md:35 configuration.md",
        ),
    )


def test_resources(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Write and test a reusable mdrefit jq selector. The caller sets the query "
            "root to a directory or document and uses the same selector unchanged. "
            "Find every existing local non-Markdown file linked or embedded in Markdown "
            "under the supplied root. Emit each unique workspace-relative path as a "
            "separate string. Leave files unchanged. Reply only with the selector, "
            "without Markdown fences."
        ),
        operation="query",
        resource_results={
            ".": (
                "assets/amber.jpg",
                "assets/teal.png",
                "notes/environment.txt",
                "notes/inventory.txt",
                "notes/review.txt",
            ),
            "docs/guide.md": (
                "assets/amber.jpg",
                "assets/teal.png",
                "notes/inventory.txt",
            ),
            "docs/operations.md": ("notes/inventory.txt", "notes/review.txt"),
            "docs/setup.md": ("notes/environment.txt",),
        },
    )


def test_repeated_headings(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "Find both level-three Before headings in docs/operations.md. "
            "Return one line each with the exact mdrefit virtual path followed by "
            "a space and the heading slug. Leave files unchanged."
        ),
        operation="query",
        answer_lines=(
            "docs/operations.md/# Operations/## Move a guide/### Before before",
            "docs/operations.md/# Operations/## Split a checklist/### Before before-1",
        ),
    )


def test_generated_index(evaluate: Evaluate) -> None:
    last_line = "See [operations](../operations.md) for the review handoff.\n"
    evaluate(
        task=(
            "Use mdrefit MCP to append a level-two Review examples section to "
            "docs/reference/checklist.md. Generate the list within the edit using jq "
            "from every level-three heading in docs/operations.md. Use one dash bullet "
            "per relative Markdown link, preserving heading titles and document order. "
            "Leave one blank line before and after the new heading. Apply the edit "
            "and reply only with the changed file path."
        ),
        operation="apply",
        changes={
            "docs/reference/checklist.md": (
                last_line,
                last_line
                + (
                    "\n## Review examples\n\n"
                    "- [Before](../operations.md#before)\n"
                    "- [After](../operations.md#after)\n"
                    "- [Before](../operations.md#before-1)\n"
                    "- [After](../operations.md#after-1)\n"
                ),
            ),
        },
        answer_lines=("docs/reference/checklist.md",),
    )
    check_generated_edit(evaluate.trace)


def test_draft_audit(evaluate: Evaluate) -> None:
    stats = evaluate(
        task=(
            "Use mdrefit MCP to preview moving docs/setup.md to docs/install.md with "
            "automatic link repair disabled. Audit the entire proposed workspace for "
            "broken links. Do not apply the edit. Return only one line per broken link "
            "in the form path:line destination status using workspace-relative source "
            "paths, destinations as written and mdrefit's status names."
        ),
        operation="prepare",
        answer_lines=(
            "README.md:5 docs/setup.md#install broken_file",
            "docs/guide.md:7 setup.md#install broken_file",
        ),
    )
    assert "apply" not in stats["cli_hints"]
    check_draft_audit(evaluate.trace)


def test_retarget(evaluate: Evaluate) -> None:
    evaluate(
        task=(
            "In docs/operations.md change the destination of the inventory reference "
            "to the workspace file notes/review.txt. Preserve its label, all uses and "
            "all fenced examples. Apply the edit and reply only with the changed file path."
        ),
        operation="apply",
        changes={
            "docs/operations.md": (
                "[inventory]: ../notes/inventory.txt",
                "[inventory]: ../notes/review.txt",
            ),
        },
        answer_lines=("docs/operations.md",),
    )


QUERY_CASES = (
    test_backlinks,
    test_frontmatter,
    test_dependencies,
    test_resources,
    test_draft_audit,
    test_repeated_headings,
)
