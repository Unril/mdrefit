---
name: mdrefit
description: "Use when querying Markdown with jq, auditing links, moving or renaming sections with link repair, or generating indexes via mdrefit CLI or MCP."
license: MIT
metadata:
  author: Nikolai Fedorov <3948696+Unril@users.noreply.github.com>
  tags: markdown
---

# Refactor Markdown with mdrefit

mdrefit treats a workspace as a tree. Markdown files contain sections, frontmatter and closing link definitions. Query any node by its virtual path. Preparing an edit saves a review. Applying it writes the proposed changes.

## Prerequisites

Use the mdrefit CLI or a connected mdrefit MCP server. mdrefit runs jq selectors internally.

Use the requested interface. Otherwise prefer MCP when available, or the CLI for pipelines. To select a different project, pass `workspace` per MCP call or run `mdrefit -W PATH COMMAND`. Keep the same workspace and state directory for saved IDs.

Open the relevant reference locally. With `mdrefit mcp --skill`, you can also append its path to `skill://mdrefit/` in an MCP resource reader. For bulk path inputs, CLI flags, output formats or exit codes, read the [mdrefit CLI guide](references/mdrefit-cli.md).

## Locate the target

For frontmatter or metadata across documents, read [frontmatter queries](references/frontmatter.md) before listing files.

For resource selectors, images, link status or retargeting a closing definition (`@references`), use [link queries and updates](references/links.md) alone. It covers traversal and jq filtering for these tasks.

Before generating an index, table of contents or other Markdown from a query, read [content generation](references/generation.md).

For heading lookup, incoming links, broken-link audits (including drafts) and heading renames, start with the recipes below. Open a reference only for missing details.

Use `mdrefit query [ROOT]` or MCP `query(root=...)`. The root defaults to the workspace. A directory lists immediate children. A file or section returns its text. Add `-s 'EXPR'` or MCP `select` to run jq. A whole node (`.`) returns `path` and `kind`. Use `keys` to list fields or `describe` for the node and its field types. Request text with `{path, content, body}`.

- List heading paths with `mdrefit query guide.md -s 'traverse | sections | .path'`. Select `{slug, path}` to compare `guide.md#setup-1` with its full heading path. An existing literal filename wins. Resolve each step against the current draft. CLI paths also accept `\`. For general traversal, node fields or review selectors, read the [mdrefit jq reference](references/mdrefit-jq.md).
- Read `mdrefit query 'guide.md/# Setup' -F raw`. Add `-s '.body'` for direct text normalized to LF.
- For incoming links to the exact node use `.backlinks[]`. Include links to its headings or other descendants with `-s 'traverse | .backlinks[] | {document, line, target}'`.
- Audit with `mdrefit query -s '.audit.broken[]'`. Check stderr or MCP `meta.skipped` even on empty results. Report incomplete coverage. MCP shows up to five examples per list. Use `skipped_count` and `excluded_count` when present.

## Preview and apply

For placement, merges, extraction, prose replacement or patches, read [editing workflows](references/editing.md). For a simple file rename use `{"op":"move","paths":["old.md"],"destination":"new.md"}`. Set `repair_links:false` only when requested.

Moves and heading renames repair links automatically. Once you know the source and destination, preview directly. Check the diff for repairs before running separate link scans.

For example, rename `# Setup` to `# Installation` and check repairs to links targeting `guide.md#setup`.

- CLI `mdrefit prepare update 'guide.md/# Setup' --scope heading --old Setup --new Installation`
- MCP `prepare_edit` takes `{"operations":[{"op":"update","paths":["guide.md/# Setup"],"scope":"heading","old":"Setup","new":"Installation"}]}`. Check its schema for other operations.

Stop on `noop` (no ID). Keep the full `edit_id`.

Review warnings, changed files and link repairs across all pages. Inspect proposed text with `mdrefit query {id}/guide.md -F raw` or MCP `query(root="{id}/guide.md")`. Audit the entire draft with `query(root="{id}/.", select=".audit.broken[]")`. A bare ID selects the review. For a preview request, report the ID and stop.

Apply only if the review matches the requested change. Use `mdrefit apply {id}` or `apply_edit(edit_id=...)`. Before reversing, review `mdrefit query {id}` or `query(root=...)`, then run `mdrefit undo {id}` or `undo_edit(edit_id=...)`.

## Troubleshooting

If an error names a saved edit, query that ID with a smaller selection instead of preparing again. On `EDIT_INCOMPLETE`, stop retrying and check the affected files. See [review and recovery](references/editing.md#review-and-recover) for pagination, missing IDs, conflicts and incomplete writes.
