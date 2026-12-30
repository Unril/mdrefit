# Common mdrefit workflows

These examples use CLI syntax. In MCP, use the same paths and jq expressions with the tool schemas. A `prepare` sequence maps to one ordered `prepare_edit.operations` array. The outer `select` reviews the edit, like CLI `--result`. An operation's own selection generates text.

For a truncated MCP response, continue with `query` and `skip=next_skip`. Keep the workspace, selection and root. Replace only an edit prefix or position with the full returned ID, preserving the path suffix. For example, `-1/.` becomes `2e50d8e9/.`. A page holds at most 32 KiB of items. If one item is too large, select smaller fields or split the output into separate records.

Start each workflow from the original [Project Atlas](https://unril.github.io/mdrefit/guides/getting-started/#example-workspace) files. `prepare` saves a preview. Substitute its full ID for `EDIT_ID`. Stop after review unless asked to apply or undo.

## Common queries

<!-- examples:queries -->

- Print a document’s heading tree. `mdrefit query docs/setup.md -s tree -F plain`
- List the exact path to each heading. `mdrefit query docs/setup.md -s 'walk | sections | .path' -F plain`
- Read only the Install section. `mdrefit query 'docs/setup.md/# Setup/## Install'`
- Find the pages linking to Install with `.backlinks[].document`. This version sorts the filenames. `mdrefit query 'docs/setup.md/# Setup/## Install' -s '[.backlinks[].document] | sort[]' -F plain`
- Read just the `status` field from a document’s frontmatter. `mdrefit query docs/operations.md -s '.frontmatter.status' -F plain`
- Check local links and heading anchors across the whole workspace. `mdrefit query -s '.audit.broken[]' --fail-if-any -F ndjson`

<!-- /examples -->

Copy the returned spelling, including parent headings, `#` markers and any sibling suffix like `[2]`. Use `/` on every platform. Omit the selection for the whole section or select `.body` for its direct text.

## Find incoming links or audit outgoing links

<!-- examples:links -->

- Find incoming links to this exact heading and their source lines. `mdrefit query 'docs/setup.md/# Setup/## Install' -s '.backlinks | sort_by(.document)[] | {source, line}' -F ndjson`
- Include links to the document and all its descendants. `mdrefit query docs/setup.md -s 'walk | .backlinks | sort_by(.document)[] | {source, line, target}' -F ndjson`
- Check outgoing links in `docs` and fail on broken targets. `mdrefit query docs -s '.audit.broken[]' --fail-if-any -F ndjson`

<!-- /examples -->

Report skipped paths from CLI stderr or MCP `meta` even when no broken links were found.

## Rename a file and heading together

Check that `docs/install.md` is vacant. The second step uses the file’s new path.

<!-- examples:rename -->

- Rename the file, then the heading at its new path. `mdrefit prepare move docs/setup.md docs/install.md + update 'docs/install.md/# Setup/## Install' --scope heading --old Install --new Installation`
- Check the repaired targets in the proposed document’s backlinks. `mdrefit query 'EDIT_ID/docs/install.md/# Setup/## Installation' -s '[.backlinks[].target] | sort[]' -F plain`
- Review the full diff before applying. Look for both link repairs and the heading change. `mdrefit query EDIT_ID -s '.diff' -F raw`
- Read the proposed document at its new path. `mdrefit query EDIT_ID/docs/install.md`
- Audit the entire proposed workspace before applying the rename. `mdrefit query EDIT_ID/. -s '.audit.broken[]' -F ndjson`
- If the labels stayed the same and you have approval, apply the edit. `mdrefit apply EDIT_ID`
- Review the inverse diff before undo. The rename now points back to `docs/setup.md` and the added lines restore `#install`. `mdrefit query EDIT_ID -s '.diff' -F raw`
- Undo the same ID to restore the file, heading and links. `mdrefit undo EDIT_ID`

<!-- /examples -->

**If the destination document exists**, move and copy append before closing definitions and merge frontmatter. Incoming top-level keys win. YAML and TOML cannot merge. Move removes the donor and copy retains it. Use copy to bring external content into the workspace.

## Reorder, extract or remove a section

Choose one operation. For a copy into a new file, check that the destination is vacant.

<!-- examples:sections -->

- Give the destination parent and the next sibling. `mdrefit prepare move 'docs/guide.md/# Guide/## Before sharing' 'docs/guide.md/# Guide' --before '## First steps'`
- Copy a section into a new file. `mdrefit prepare copy 'docs/guide.md/# Guide/## First steps' docs/tutorials/first-steps.md`
- Remove a section and its descendants. Check for links that would lose their targets. `mdrefit prepare remove 'docs/guide.md/# Guide/## Before sharing'`

<!-- /examples -->

## Limit a replacement

Choose one command. Use `--unique` when each target must match exactly once.

<!-- examples:update -->

- Replace one match in prose. `mdrefit prepare update 'docs/setup.md/# Setup/## Install' --scope prose --old 'repository root' --new 'project root' --unique`
- Use workspace paths to change a link destination. `mdrefit prepare update docs/guide.md --scope file_link --old docs/operations.md --new docs/index.md`
- Target the YAML block directly. `mdrefit prepare update docs/operations.md/@frontmatter.yaml --scope all --old 'status: reviewed' --new 'status: published'`

<!-- /examples -->

| Scope | What changes | When to supply `old` |
| - | - | - |
| `prose` | Prose and visible link labels, excluding headings, code and destinations. | Always. |
| `file_link` | Local targets given as workspace paths. Keeps query strings and fragments. | Always. |
| `body` | Document preamble, direct section text, frontmatter interior or closing definitions. | Omit to replace the entire body. |
| `heading` | Title or level of one section. | Omit for a complete new heading including `#` markers. |
| `all` | Document after frontmatter or section subtree, including code. Address `@frontmatter.yaml`, `@frontmatter.toml` or `@references` separately. | Required for a section. Omit to replace a document's Markdown or a selected block. |

For a contextual MCP change, read the current target first and use the MCP-only `patch` operation for V4A hunks.

## Work with closing reference definitions

`@references` selects the final group of top-level definitions. Treat each preview separately and use its own ID for the following query.

<!-- examples:references -->

- Read the closing definitions separately from the last section. `mdrefit query docs/operations.md/@references`
- Compare the target written in the definition with the file it resolves to. `mdrefit query docs/operations.md/@references -s '.resolved_links[] | {label, target, resolved, status}' -F ndjson`
- Retarget the definition. Give `file_link` both paths from the workspace root. `mdrefit prepare update docs/operations.md/@references --scope file_link --old notes/inventory.txt --new notes/review.txt`
- Check the draft. The label stays the same and the new target is relative to `docs/operations.md`. `mdrefit query EDIT_ID/docs/operations.md/@references`
- Copy just the definitions to another document. The original block stays in place. `mdrefit prepare copy docs/operations.md/@references notes/decisions.md/@references`
- Check that the copied link still reaches the same file. Both files now live in `notes`. `mdrefit query EDIT_ID/notes/decisions.md/@references`
- Merge a new label into the existing block. Write its target relative to the document. `mdrefit prepare insert docs/operations.md/@references --content '[checklist]: reference/checklist.md'`
- Verify that the draft contains both definitions. `mdrefit query EDIT_ID/docs/operations.md/@references`
- Inserting the same label and target again skips the step. No edit ID is created. `mdrefit prepare insert docs/operations.md/@references --content '[inventory]: ../notes/inventory.txt'`
- Reusing a label for a different target fails. Choose a new label or use `update` to retarget existing uses. `mdrefit prepare insert docs/operations.md/@references --content '[inventory]: ../notes/review.txt'`
- Preview removing the entire block. Leave this preview unapplied because the text still uses `[inventory]`. `mdrefit prepare remove docs/operations.md/@references`
- Convert the only use to an inline link and remove the block in one edit. `mdrefit prepare update docs/operations.md --scope all --old '[inventory link][inventory]' --new '[inventory link](../notes/inventory.txt)' + remove docs/operations.md/@references`

<!-- /examples -->

## Generate a table of contents

Choose one command. The first creates a new file in Atlas. The second assumes `## Contents` already exists under `# Setup`. Read it first because the update replaces its entire direct body.

<!-- examples:index -->

- Generate a new index through H3. Review its proposed content with `--result`. `mdrefit prepare insert index.md --from docs/setup.md -s 'walk | toc(3)' --result '.changes[].after' -F raw`
- Refresh just the body, excluding the Contents heading from the generated list. `mdrefit prepare update 'docs/setup.md/# Setup/## Contents' --scope body --from docs/setup.md -s 'walk | sections | select(.level == 2 and .title != "Contents") | "- " + md_link' -F json`

<!-- /examples -->

The query reads the draft at that step. Strings join with LF. No results produce empty text for insert and generated copy. An update rejects no results to prevent accidental deletion. Emit `""` to clear a body deliberately.

## Review, apply or undo

For large edits, select `.changes[] | {path, old_path, derived, trimmed}` first. Filtering the preview leaves the whole edit in scope. Use `mdrefit status` to recover an ID. A new preview changes what `-1` selects.

- After apply, the bare ID previews undo. A path under the ID reads the verified applied state.
- Undoing a pending preview only marks it undone. An undone edit can be applied again after revalidation.
- If the preview needs revision, prepare a new sequence. If output fails after saving an ID, query that ID with a narrower selection.
- On a conflict, inspect the current files before retrying. For `EDIT_INCOMPLETE`, stop retrying that ID, report any `uncertain_paths` and follow the [recovery guide](https://unril.github.io/mdrefit/concepts/safety-and-transactions/#incomplete-edits).
