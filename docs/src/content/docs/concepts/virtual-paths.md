---
title: Virtual Paths
description: Address a Markdown section, frontmatter or closing reference definitions by path. Disambiguate repeated headings and escape special characters.
sidebar:
  order: 1
---

A virtual path (`VfsPath`) lets you select a section inside a file just as you select a file inside a directory. Start at the workspace root and include each parent heading with its `#` markers.

CLI paths accept both `/` and `\`. In PowerShell, you can complete a filename and append a heading, as in `mdrefit query '.\docs\operations.md/# Operations'`. Output always uses `/`. Use `/` in JSON, MCP and glob patterns.

Match the capitalization of each file and directory exactly, even on a case-insensitive disk. Use a move to change capitalization. A copy needs a separate destination.

- **Reading.** Queries, copies and [generated content](/mdrefit/guides/querying-with-jq/#generate-content-in-the-cli-or-mcp) can read absolute paths and paths starting with `../`. Relative paths start at the workspace root.
- **Writing.** Every write must stay inside the workspace. That includes the source of a move, since the original disappears.
- **Ignored directories.** Naming an ignored directory explicitly as a query root or directory-merge source includes that directory. Nested `.gitignore` rules still apply. See [platform and filesystem notes](/mdrefit/concepts/safety-and-transactions/#platform-and-filesystem-notes) for linked paths and ignored entries.

## Find the path to a section

In [Project Atlas](/mdrefit/guides/getting-started/#example-workspace), `docs/operations.md` has two sections named `### Before`. One covers moving a guide. The other covers splitting a checklist. Follow the parent headings to tell them apart.

```mermaid
treeView
    accTitle: Selected paths in docs/operations.md
    accDescr: The Operations heading contains Move a guide and Split a checklist, each with Before and After subsections. Frontmatter and closing references belong directly to operations.md.
    docs/
        operations.md
            "@frontmatter.yaml" ## status: reviewed
            "# Operations"
                "## Move a guide"
                    "### Before"
                    "### After"
                "## Split a checklist"
                    "### Before" :::highlight
                    "### After"
            "@references" ## inventory link
```

The highlighted section’s path is `docs/operations.md/# Operations/## Split a checklist/### Before`. The optional frontmatter and closing definitions sit directly under the file, outside all sections.

The diagram shows part of the guide. Use `traverse` to see every node or `tree` for a [heading outline](/mdrefit/guides/querying-with-jq/#combine-an-outline-with-a-query) without metadata or definitions.

<!-- examples:addresses -->

**Before** — `docs/operations.md` contains nested headings, frontmatter and a closing link definition.

List every address. Copy a full path into a CLI command or MCP argument.

```sh
mdrefit query docs/operations.md -s 'traverse | .path'
```

```text title="stdout"
docs/operations.md
docs/operations.md/@frontmatter.yaml
docs/operations.md/# Operations
docs/operations.md/# Operations/## Prepare a review
docs/operations.md/# Operations/## Triage
docs/operations.md/# Operations/## Review handoff
docs/operations.md/# Operations/## Routine maintenance
docs/operations.md/# Operations/## Move a guide
docs/operations.md/# Operations/## Move a guide/### Before
docs/operations.md/# Operations/## Move a guide/### After
docs/operations.md/# Operations/## Split a checklist
docs/operations.md/# Operations/## Split a checklist/### Before
docs/operations.md/# Operations/## Split a checklist/### After
docs/operations.md/@references
```

<!-- /examples -->

A section includes its heading and all descendants. To replace just its text before the first child, [update the body](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits).

## Address files, headings, and frontmatter

Use an empty string for the workspace root. Omit the trailing slash for directories and include the extension for files.

| Target | Example `VfsPath` |
| - | - |
| Workspace root | `""` |
| Directory | `docs/tutorials` |
| File | `docs/guide.md` |
| Section and its children | `docs/guide.md/# Guide/## Setup` |
| Second Notes sibling | `docs/guide.md/# Guide/## Notes[2]` |
| YAML frontmatter (`---`) | `docs/guide.md/@frontmatter.yaml` |
| TOML frontmatter (`+++`) | `docs/guide.md/@frontmatter.toml` |
| Final block of top-level link definitions | `docs/guide.md/@references` |

Frontmatter paths select the text between the delimiters.

## Read closing reference definitions

`@references` selects the final group of top-level link definitions, including any blank lines between them. Definitions earlier in the document stay where they were written. Editing the last section leaves the closing block intact.

<!-- examples:definitions -->

**Before** — The text `[inventory link][inventory]` in `docs/operations.md` uses the closing definition `[inventory]: ../notes/inventory.txt`.

Read the closing definitions separately from the last section.

```sh
mdrefit query docs/operations.md/@references
```

```text title="stdout"
[inventory]: ../notes/inventory.txt
```

Compare the target written in the definition with the file it resolves to.

```sh
mdrefit query docs/operations.md/@references -s '.resolved_links[] | {label, target, resolved, status}' -F json
```

<!-- dprint-ignore -->
```json title="stdout"
[
  {
    "label": "inventory",
    "target": "../notes/inventory.txt",
    "resolved": "notes/inventory.txt",
    "status": "ok"
  }
]
```

<!-- /examples -->

See how to [retarget, copy, merge or remove definitions](/mdrefit/guides/cli-workflows/#edit-closing-reference-definitions).

## Distinguish repeated headings

Two `### Notes` headings under different parents already have distinct paths. If two siblings have the same title **and level**, use `[1]` for the first, `[2]` for the second and so on. Query again after reordering siblings. The numbers describe their current order.

## Escape special characters

Escape a literal `/`, `\`, `[` or `]` within a name with a backslash. For example, `## I/O [draft]` becomes `## I\/O \[draft\]`. Escapes take priority over separators, so use `docs/\[draft\].md` for a filename starting with a bracket. Quote the entire path in the shell. JSON strings require a second backslash for each escape. Use [JSON pipelines](/mdrefit/guides/cli-workflows/#compose-shell-pipelines) to pass paths between commands without retyping them.

If a live query path looks like an edit ID or prefix, put `./` before it. For example, `mdrefit query ./abc` selects a live path named `abc`. Without that prefix, `mdrefit query abc` looks up a saved edit.
