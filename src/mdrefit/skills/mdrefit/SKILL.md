---
name: mdrefit
description: "Use mdrefit's CLI or MCP tools to query Markdown headings, links and frontmatter with jq, audit broken links, move or rename files and sections with link repair, or preview, apply and undo edits."
---

# Refactor Markdown with mdrefit

Use mdrefit when the task depends on Markdown structure, links between documents or a reviewable change across files. It addresses a heading, frontmatter block or closing reference list like a file.

## Choose a reference

Read only the file needed for the task. Use the relative links locally or append the path to `skill://mdrefit/` in an MCP resource reader.

- [Workflows](references/workflows.md) — find queries for headings, sections, backlinks, frontmatter and link audits. Follow recipes for edits, closing reference definitions, tables of contents, review and recovery.
- [jq reference](references/jq.md) — look up mdrefit functions and fields for nodes, links, audits, edits and individual changes.
- [CLI choices](references/cli.md) — choose input forms, shared options, output formats and query exit codes. For MCP arguments use the tool schemas.

## Work in the right workspace

Use the requested interface. Run the CLI from the project root or set `-W PATH` before the command. In MCP, call `workspace` to confirm an uncertain root. Both interfaces share edit IDs when they use the same workspace and state directory.

Query first and reuse the exact `.path`. Preview changes with `prepare` or `prepare_edit`. Check affected paths, warnings and link repairs. If preparation returns `noop`, stop. It created no edit. Otherwise keep the full ID for review and retries. For a preview request, return it and stop. Apply only authorized changes.
