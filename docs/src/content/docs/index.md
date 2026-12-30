---
title: mdrefit
head:
  - tag: title
    content: Refactor Markdown with the CLI or MCP | mdrefit
description: Move sections, split Markdown files and repair local links. Preview, apply and undo edits with the CLI or MCP server.
tableOfContents: false
hero:
  tagline: Query Markdown headings and links with jq. Move sections or files, preview link repairs, and apply or undo changes from the CLI or MCP.
  image:
    file: ../../assets/logo.svg
    alt: mdrefit logo
  actions:
    - text: Get started
      link: /mdrefit/guides/getting-started/
      icon: right-arrow
    - text: Set up MCP
      link: /mdrefit/guides/mcp-setup/
      variant: secondary
---

## Common queries

After [installation](/mdrefit/guides/getting-started/#install-mdrefit), run these read-only queries from the root of [Project Atlas](/mdrefit/guides/getting-started/#example-workspace) or use your own workspace paths. The `$` marks the command. The lines below it show the result.

<!-- examples:queries -->

**List a document’s headings as section paths.**

```sh
$ mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
docs/setup.md/# Setup
docs/setup.md/# Setup/## Requirements
docs/setup.md/# Setup/## Install
```

**Quote the full path for Install to read only that section.**

````sh
$ mdrefit query 'docs/setup.md/# Setup/## Install'
## Install

Run the installation command from the repository root.

```sh
uv sync
```
````

**Find the pages that link directly to the Install heading.**

```sh
$ mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks[].document' -F plain
docs/guide.md
README.md
```

**Read just the `status` field from a document’s frontmatter.**

```sh
$ mdrefit query docs/operations.md -s '.frontmatter.status' -F plain
reviewed
```

**Check local links and heading anchors across the whole workspace.**

```sh
$ mdrefit query -s '.audit.broken[]' --fail-if-any
meta: scanned=20 excluded=0 skipped=0 total=0
```

<!-- /examples -->

The audit scanned all 20 Markdown documents in Atlas and found no broken links (`total=0`). Check [the scan counts](/mdrefit/guides/cli-workflows/#audit-links-in-ci) for skipped or excluded files. The audit never fetches web URLs.

Next, [find documents by frontmatter](/mdrefit/guides/querying-with-jq/#filter-and-aggregate-records) or [generate a table of contents](/mdrefit/guides/querying-with-jq/#generate-a-table-of-contents).

## Move a folder and repair its links

For this edit, switch to a [disposable copy of Project Atlas](/mdrefit/guides/getting-started/#example-workspace).

<!-- examples:move -->

**Before** — Three files in `docs/tutorials` have links from seven other files. The path `guides/tutorials` is vacant.

Preview moving the tutorials and repairing their links.

```sh
mdrefit prepare move docs/tutorials guides/tutorials
```

```text title="stdout"
docs/concepts/index.md (+1 -1, derived)
docs/concepts/notes.md (+1 -1, derived)
docs/index.md (+2 -2, derived)
docs/operations.md (+1 -1, derived)
docs/reference/index.md (+1 -1, derived)
docs/tutorials/first-note.md -> guides/tutorials/first-note.md (+2 -2, moved)
docs/tutorials/index.md -> guides/tutorials/index.md (+3 -3, moved)
docs/tutorials/organize.md -> guides/tutorials/organize.md (+3 -3, moved)
notes/glossary.md (+1 -1, derived)
README.md (+1 -1, derived)
Prepared MOVE_ID · 10 files · +16 -16
```

**After** — The preview lists three moves and seven automatic link repairs (`derived`). Files stay unchanged until you apply the edit.

<!-- /examples -->

Use `mdrefit status` to find your preview ID if you lose it.

Enter your full ID in `MOVE_ID` below. It fills in the remaining commands on this page. [Review the entire diff](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches) before applying.

```sh placeholder="MOVE_ID"
mdrefit query MOVE_ID -s '.diff' -F raw
```

The preview shows how the link in `README.md` would change.

```diff
-| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
+| [Tutorials](guides/tutorials/index.md) | Walk through common tasks |
```

Links inside the moved files change too. From `guides/tutorials/first-note.md`, the link must go up two directories to reach `docs/guide.md`.

```diff
-1. Read the [guide](../guide.md).
+1. Read the [guide](../../docs/guide.md).
```

If the changes look right, apply the edit.

```sh placeholder="MOVE_ID"
$ mdrefit apply MOVE_ID
Applied MOVE_ID · 10 files
```

After applying, run the diff query again to preview the reversal. To undo the move and its link repairs, use the same ID.

```sh placeholder="MOVE_ID"
$ mdrefit undo MOVE_ID
Undone MOVE_ID · 10 files
```

Undo uses [saved history](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits). Edits become eligible for cleanup one day after their last state change. You can also [review an agent's edit in your terminal](/mdrefit/guides/mcp-setup/#review-an-agents-edit-in-the-cli) when the CLI and MCP server share a workspace and state directory.

## What mdrefit supports (and leaves alone)

| Area | Behavior |
| - | - |
| [Markdown paths](/mdrefit/concepts/virtual-paths/) | Address files, headings (H1-H6), YAML or TOML frontmatter and closing reference definitions. |
| [Queries](/mdrefit/guides/querying-with-jq/) | Use jq to filter [fields](/mdrefit/reference/query-fields/) such as heading levels, incoming links and preview diffs. |
| [Formatting](/mdrefit/concepts/safety-and-transactions/#formatting-fidelity-and-link-repair-guarantees) | Preserve untouched text, fenced code, indentation, the UTF-8 BOM and line endings. |
| [Link repair](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory) | Update local links, images and reference definitions, including heading anchors. Leave web URLs, `[[wikilinks]]` and site paths such as `/docs/...` alone. |
| [Safety limits](/mdrefit/concepts/safety-and-transactions/#size-limits) | Respect `.gitignore` during scans. Reads can follow links outside the workspace. Writes stay inside it. Allow about 5 MiB per file and 20 MiB of undo data per edit. |
