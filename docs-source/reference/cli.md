---
title: CLI Reference
description: Command syntax, options and exit codes for mdrefit.
---

<!-- {cli.usage} -->

## Global options and commands

Put global options before the command, as in `mdrefit -W ./project query docs`. See [virtual paths](/mdrefit/concepts/virtual-paths/) for selecting a section and [output formats](/mdrefit/reference/output-formats/) for choosing a format.

<!-- {cli.index} -->

<!-- {cli.global} -->

## mdrefit query

[Examples](/mdrefit/guides/querying-with-jq/#your-first-query)

<!-- {cli.query} -->

## mdrefit help

Look up [jq fields and helpers](/mdrefit/reference/query-fields/) offline. Try `mdrefit help jq .backlinks` for a field or `mdrefit help jq toc` for all overloads.

<!-- {cli.help} -->

## mdrefit prepare

[Examples](/mdrefit/guides/cli-workflows/#combine-operations-in-one-edit) · [MCP `prepare_edit`](/mdrefit/reference/mcp-tools/#prepare_edit)

Choose a step to [move](#mdrefit-prepare-move), [copy](#mdrefit-prepare-copy), [insert](#mdrefit-prepare-insert), [remove](#mdrefit-prepare-remove) or [update](#mdrefit-prepare-update) content.

<!-- {cli.prepare} -->

The position of `--from-json` determines the input. `prepare --from-json FILE` reads an array of operations. `prepare move --from-json FILE --to DESTINATION` reads paths for one step.

### mdrefit prepare move

[Examples](/mdrefit/guides/cli-workflows/#rename-a-file-or-directory)

<!-- {cli.prepare-move} -->

### mdrefit prepare copy

[Examples](/mdrefit/guides/cli-workflows/#copy-content)

<!-- {cli.prepare-copy} -->

### mdrefit prepare insert

[Examples](/mdrefit/guides/cli-workflows/#insert-sections-and-manage-frontmatter)

<!-- {cli.prepare-insert} -->

### mdrefit prepare remove

[Examples](/mdrefit/guides/cli-workflows/#remove-content)

<!-- {cli.prepare-remove} -->

### mdrefit prepare update

[Examples](/mdrefit/guides/cli-workflows/#scoped-updates-and-contextual-edits)

<!-- {cli.prepare-update} -->

## mdrefit apply

[Examples](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit)

<!-- {cli.apply} -->

## mdrefit undo

[Examples](/mdrefit/guides/getting-started/#preview-apply-and-undo-an-edit)

<!-- {cli.undo} -->

## mdrefit status

[Examples](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches)

<!-- {cli.status} -->

## mdrefit gc

[Examples](/mdrefit/concepts/safety-and-transactions/#manage-saved-edits)

<!-- {cli.gc} -->

## mdrefit mcp

[Examples](/mdrefit/guides/mcp-setup/)

<!-- {cli.mcp} -->

## Exit codes

| Exit | Meaning |
| -: | - |
| `0` | Success, including a no-op or a verified `apply` retry |
| `1` | File, symlink or storage failure (`STORE_ERROR`, `SYMLINK_UNSUPPORTED`, `DECODE_ERROR`, `IO_ERROR`, `FILE_TOO_LARGE`, `UNSUPPORTED_LINE_ENDINGS`), including `WRITE_FAILED` and `EDIT_INCOMPLETE` |
| `2` | Invalid input, such as a bad flag, JSON value, glob, or `StorageErrorCode` path/workspace error (`PATH_RESERVED`, `PATH_OUTSIDE_WORKSPACE`, `INVALID_WORKSPACE`) |
| `3` | Conflict (`missing`, `ambiguous`, `occupied`, `modified`, `constraint`, including an ambiguous edit ID, `FILE_CHANGED` or `UNDO_FILE_CHANGED`), `EDIT_EXPIRED`, `WORKSPACE_BUSY` or no results with `-e` |
| `4` | `--fail-if-any` found at least one result |
| `5` | The link audit skipped paths |
| `130` | Interrupted by Ctrl+C (`SIGINT`) |

For a completed query, a match with `--fail-if-any` takes precedence over skipped paths. Skipped paths take precedence over an empty result with `-e`.
