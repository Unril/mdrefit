# Common mdrefit workflows

These examples use CLI syntax. In MCP, use the same paths and jq expressions with the tool schemas. A `prepare` sequence maps to one ordered `prepare_edit.operations` array. The outer `select` reviews the edit, like CLI `--result`. An operation's own selection generates text.

For a truncated MCP response, continue with `query` and `skip=next_skip`. Keep the workspace, selection and root. Replace only an edit prefix or position with the full returned ID, preserving the path suffix. For example, `-1/.` becomes `2e50d8e9/.`. A page holds at most 32 KiB of items. If one item is too large, select smaller fields or split the output into separate records.

These examples use [Project Atlas](https://unril.github.io/mdrefit/guides/getting-started/#example-workspace). Start each workflow from the original files. `mdrefit prepare` saves a preview without applying it.

## Find and read a section

```sh examples="list-sections read-section"
mdrefit query docs/setup.md -s 'walk_nodes | sections | .path' -F plain
mdrefit query 'docs/setup.md/# Setup/## Install'
```

Copy the returned spelling, including parent headings, `#` markers and any sibling suffix like `[2]`. Use `/` on every platform. Omit the selection for the whole section or select `.body` for its direct text.

## Find incoming links or audit outgoing links

```sh examples="heading-backlinks subtree-backlinks audit-docs"
mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks[] | {source, line}'
mdrefit query docs/setup.md -s 'walk_nodes | .backlinks[] | {source, line, target}'
mdrefit query docs -s '.audit.broken[]' --fail-if-any
```

The first query finds links to exactly one heading. The second includes the document and every heading. The audit checks outgoing links in the whole directory. Report skipped paths from CLI stderr or MCP `meta` even when no broken links were found.

## Rename a file and heading together

```sh examples="rename-and-update"
mdrefit prepare move docs/setup.md docs/install.md + update 'docs/install.md/# Setup/## Install' --scope heading --old Install --new Installation
```

Check that `docs/install.md` is vacant for a rename. The second step sees the new path. Review inbound links for both the new filename and `#installation`.

**If the destination document exists**, move and copy append before closing definitions and merge frontmatter. Incoming top-level keys win. YAML and TOML cannot merge. Move removes the donor and copy retains it. Use copy to bring external content into the workspace.

## Reorder, extract or remove a section

Choose one operation. For reordering, give the destination parent and the next sibling. To extract while keeping the original, copy to a vacant path. To delete the subtree, remove its root and check for dangling links.

```sh examples="reorder-section copy-section remove-section"
mdrefit prepare move 'docs/guide.md/# Guide/## Before sharing' 'docs/guide.md/# Guide' --before '## First steps'
mdrefit prepare copy 'docs/guide.md/# Guide/## First steps' docs/tutorials/first-steps.md
mdrefit prepare remove 'docs/guide.md/# Guide/## Before sharing'
```

## Limit a replacement

```sh examples="replace-prose retarget-link update-frontmatter"
mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope prose --old 'repository root' --new 'project root' --unique
mdrefit prepare update docs/guide.md --scope file_link --old docs/operations.md --new docs/index.md
mdrefit prepare update docs/operations.md/@frontmatter.yaml --scope all --old 'status: reviewed' --new 'status: published'
```

| Scope | What changes | When to supply `old` |
| - | - | - |
| `prose` | Prose and visible link labels, excluding headings, code and destinations. | Always. |
| `file_link` | Local targets given as workspace paths. Keeps query strings and fragments. | Always. |
| `body` | Document preamble, direct section text, frontmatter interior or closing definitions. | Omit to replace the entire body. |
| `heading` | Title or level of one section. | Omit for a complete new heading including `#` markers. |
| `all` | Document after frontmatter or section subtree, including code. Address `@frontmatter.yaml`, `@frontmatter.toml` or `@references` separately. | Required for a section. Omit to replace a document's Markdown or a selected block. |

For a contextual MCP change, read the current target first and use the MCP-only `patch` operation for V4A hunks.

## Generate a table of contents

```sh examples="new-contents"
mdrefit prepare insert index.md --from docs/setup.md -s 'walk_nodes | toc(3)' --result '.changes[] | {path, trimmed}'
```

This creates a new index through H3 with links relative to `index.md`. To refresh an existing contents section, update its `body` without `--old` and exclude that section from the input. The generator reads the draft at that step.

Strings join with LF. No results produce empty text for insert and generated copy. An update rejects no results to prevent accidental deletion. Emit `""` to clear a body deliberately.

## Review, apply or undo

Replace `2e50d8e9` with the full ID from the rename preview.

```sh
mdrefit query 2e50d8e9 -s '.changes[] | {path, old_path, derived, trimmed}'
mdrefit query 2e50d8e9/docs/install.md
mdrefit query 2e50d8e9/. -s '.audit.broken[]'
```

Review every affected path, including automatic link repairs. Select `.diff` for full changes. Filtering the preview leaves the whole edit in scope. Use `mdrefit status` to recover an ID. A new preview changes what `-1` selects.

- Apply a reviewed change with `mdrefit apply 2e50d8e9`. The bare ID now previews undo. A path under the ID reads the verified applied state.
- Reverse it with `mdrefit undo 2e50d8e9`. Undoing a pending preview only marks it undone. An undone edit can be applied again after revalidation.
- If the preview needs revision, prepare a new sequence. If output fails after saving an ID, query that ID with a narrower selection.
- On a conflict, inspect the current files before retrying. For `EDIT_INCOMPLETE`, stop retrying that ID, report any `uncertain_paths` and follow the [recovery guide](https://unril.github.io/mdrefit/concepts/safety-and-transactions/#incomplete-edits).
