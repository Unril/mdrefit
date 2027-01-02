---
title: Output Formats
description: Choose a CLI output format for the terminal, shell pipelines and file exports.
---

mdrefit uses `text` when stdout goes to a terminal and `ndjson` when you pipe or redirect it. Use `-F` or `--format` to override the default. Piping input alone leaves the default unchanged.

## Choose a format

| Format | Use it for | Commands |
| - | - | - |
| `text` | Read results and review edits | All data commands |
| `ndjson` | Stream one JSON value per line | All data commands |
| `json` | Parse one complete JSON document | All data commands |
| `table` | Compare records in columns | [`query`](/mdrefit/reference/cli/#mdrefit-query), [`prepare`](/mdrefit/reference/cli/#mdrefit-prepare), [`status`](/mdrefit/reference/cli/#mdrefit-status) |
| `raw` | Export one scalar without adding a newline | [`query`](/mdrefit/reference/cli/#mdrefit-query), [`prepare`](/mdrefit/reference/cli/#mdrefit-prepare) |
| `patch` | Export a unified diff | [`query`](/mdrefit/reference/cli/#mdrefit-query), [`prepare`](/mdrefit/reference/cli/#mdrefit-prepare) |

## Default output

| Request | Terminal (`text`) | Pipe or file (`ndjson`) |
| - | - | - |
| [`query`](/mdrefit/reference/cli/#mdrefit-query) file, section, frontmatter or references | Source without an added newline | One JSON string with escaped line breaks |
| Directory | Immediate paths, with a trailing slash for directories | One object per child |
| Selection | Append LF only if missing | One JSON value per result |
| [`query`](/mdrefit/reference/cli/#mdrefit-query) saved edit or [`prepare`](/mdrefit/reference/cli/#mdrefit-prepare) | File summaries and totals | One review object with ID and warnings |
| Preparation with no net change | Warnings on stderr only | One `noop` object with warnings and no ID |
| [`status`](/mdrefit/reference/cli/#mdrefit-status) | Newest five plus busy or incomplete edits | One object per edit |
| [`apply`](/mdrefit/reference/cli/#mdrefit-apply) or [`undo`](/mdrefit/reference/cli/#mdrefit-undo) | One outcome line and separate warnings | One object with status, ID, counts and warnings |
| [`gc`](/mdrefit/reference/cli/#mdrefit-gc) | Removal count | One object with `removed` |

## Compare formats

`mdrefit query guide.md` reads the file text. Add `-s '.'` to get the file record or `-s '.body'` to select its body. On a directory, `-s '.'` selects the directory itself instead of listing its children.

Suppose `guide.md` has two headings, `Introduction` and `Installation`. Change `-F text` to `-F ndjson` or `-F json` to compare the same titles.

```sh
mdrefit query guide.md -s 'traverse | sections | .title' -F text
```

**Text** prints each title on its own line.

```text
Introduction
Installation
```

**NDJSON** quotes each string and escapes embedded line breaks.

```text
"Introduction"
"Installation"
```

**JSON** collects the results of a live query in one array.

```json
["Introduction", "Installation"]
```

**Raw** fails because the query returned two values.

When [piping paths into a preparation](/mdrefit/guides/cli-workflows/#compose-shell-pipelines), pair NDJSON with `--from-json -` and text with `--from-lines -`.

## Empty values and newlines

Replace the selector after `-s` with any expression below. LF means one line feed. Plain selected text preserves whitespace and existing line endings. It adds one LF only when the value lacks a final LF. Each JSON document ends with LF. Errors leave stdout empty in these examples.

| Expression | Text | NDJSON | JSON | Raw |
| - | - | - | - | - |
| `empty` | No output | No output | `[]` | Error |
| `null` | `null` + LF | `null` + LF | `[null]` | No output |
| `""` | LF | `""` + LF | `[""]` | No output |
| `"a\n"` | `a` + LF | `"a\n"` + LF | `["a\n"]` | `a` + LF |
| `"a\n\n"` | `a` + LF + LF | `"a\n\n"` + LF | `["a\n\n"]` | `a` + LF + LF |
| `[1,2]` | `[1, 2]` + LF | `[1,2]` + LF | `[[1,2]]` | Error |

## Export exact content

Redirecting `mdrefit query guide.md > guide.txt` writes a quoted JSON string. Use `-F raw` to preserve the file's BOM, line endings and any missing final newline. Replace `EDIT_ID` with a saved edit ID to export the projected file or the entire diff.

```sh
mdrefit query guide.md -F raw > ../guide.txt
mdrefit query EDIT_ID/guide.md -F raw > ../expected.md
mdrefit query EDIT_ID -F patch > ../edit.patch
```

- `raw` requires exactly one scalar. It writes strings verbatim, uses JSON spelling for booleans and finite numbers, and succeeds silently for null. A truncated page fails even if only one scalar is visible.
- `patch` requires a [complete edit or preparation](/mdrefit/guides/cli-workflows/#inspect-previews-recent-edits-and-export-patches). Omit selectors and limits. Clipped changes and changes a unified diff cannot represent fail before output.

## Display tables

Select one object per row or a single array of objects. Scalar rows fail. Empty results and objects without columns produce no output.

```sh
mdrefit query guide.md -s 'traverse | sections | {title, level}' -F table
```

For an H1 followed by an H2, the numeric column aligns right.

```text
title        │ level
─────────────┼──────
Introduction │     1
Installation │     2
```

Missing keys leave blank cells. Explicit nulls appear as `null`, dimmed when styled. Ordinary strings display literally and nested values occupy one cell. Limited terminals use ASCII separators.

To compare highlighted code with its location, run `mdrefit query guide.md -s '.all_code_blocks[] | {line, code}' -F table`. The terminal uses the source language for each code cell. In `mdrefit status`, styling distinguishes edit IDs, states and timestamps.

For a stream of arrays such as `.links` across multiple documents, flatten each array with `.[]?` before building a table: `mdrefit query docs -s 'traverse | documents | .links[]?' -F table`.

## Select from a saved edit

Use `query -s EXPR` to select from a saved review or `prepare --result EXPR` to select while preparing it. Inside a preparation step, `-s` generates input. This query streams one change per line.

```sh
mdrefit query EDIT_ID -s '.changes[]' -F ndjson
```

With `-F json`, a review or projected path returns one object with `edit_id`, `mode`, `items`, `warnings` and paging information. Selecting `1,2` puts `[1,2]` in `items`. An empty selection preserves the ID. Preparation adds `stats`, `diff_stats` and `replacements` for the full edit. The `apply`, `undo` and `gc` commands also return one JSON object each.

## Limit reviews and history

Queries return all results unless you set `--limit`. Check `truncated` and `next_skip` in a limited review. Only MCP accepts `skip=next_skip` to continue a page.

`status` uses the same table for text and table output and reports omitted rows on stderr. By default, JSON returns all edits in the current workspace as an array and NDJSON writes one object per edit. Empty history produces `[]` in JSON and no lines in NDJSON.

Use `-n N` to limit history, `-n 0` for all rows and `--all` for all workspaces. Busy and incomplete edits keep their positions even beyond the limit.

## Edit IDs and warnings

Scan diagnostics can appear on stderr in any format. For saved edits, check the format and request to locate the ID and warnings.

| Format | Request | stdout | stderr |
| - | - | - | - |
| JSON | Review, preparation or projected path | Object with ID and warnings | No edit messages |
| NDJSON | Full review or preparation | Object with ID and warnings | No edit messages |
| Text | Full preparation | Summary with ID | Warnings (up to 5 unresolved references) |
| Text | Full saved review | Summary | Edit label and warnings (up to 5 unresolved references) |
| Text or NDJSON | Selection or projected path | Values | Edit label and warnings |
| Raw, table or patch | Any supported export | Export | Edit label and warnings |

Text output caps unresolved-reference warnings at five (showing a count and follow-up command for the rest) in full preparation, full saved review, and `apply`/`undo`.

An empty selection still reports the prepared edit ID. A no-op has no ID. With `--result` (`text`, `ndjson`, `table`, `raw`) or bare `patch`, a no-op emits only warnings on stderr.

If rendering fails after preparation, check stderr for the saved ID. For example, `--result '.changes[].after' -F raw` fails when two files change. Inspect the saved edit with `mdrefit query EDIT_ID -s '.changes[].path'` to avoid preparing it again.

## Audit diagnostics and errors

Check stderr even when stdout is empty. Exclusions follow scan rules. Skipped paths mean coverage is incomplete. Read `.audit.skipped[]` for details. [MCP audit metadata](/mdrefit/reference/mcp-tools/#results-and-errors) samples long lists and reports full counts.

Use `--error-format json` to receive CLI errors as one JSON object on stderr, including invalid global options. Errors share the envelope `error`, `message`, optional `code`, `reason`, `path` (on `CommitError`), `uncertain_paths` (on `EDIT_INCOMPLETE`), `cleanup_warnings` (on `CommitError`), and CLI `warnings` (storage warnings emitted during the failed command). `--error-format json` governs errors only; warnings from successful commands remain human-readable on stderr. Ctrl+C prints a text diagnostic and exits with code 130.

A completed query can return a nonzero status without a JSON error. Check the [exit codes](/mdrefit/reference/cli/#exit-codes) for an empty selection with `-e`, a match with `--fail-if-any` or an incomplete audit.

## Terminal formatting

Terminal JSON wraps to fit. Redirected JSON stays compact. NDJSON always writes one value per line.

Terminal previews can change whitespace and control characters. To export one parsed code block, select its `.code` with `-F raw`. For the original file bytes, [export the file directly](#export-exact-content).

`--color auto` styles terminals unless `NO_COLOR` is nonempty. Override with `always` or `never`. Raw, patch and JSON errors stay plain.
