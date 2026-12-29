# mdrefit CLI choices

Use `mdrefit [GLOBAL OPTIONS] COMMAND`. For one command's full syntax, append `--help` at that level, for example `mdrefit prepare update --help`.

## Choose the input

| Task | Command form |
| - | - |
| Read or select | `query [ROOT]`. Omit the root for the workspace. A bare ID selects a review, `ID/path` selects its result and `./abc` forces a live path. |
| Preview one or more steps | `prepare STEP [+ STEP ...]`. Each step reads the previous step's result. Pass a literal plus with `--content=+` or `--new=+`. |
| Move or copy | `move SOURCE DEST` or `copy SOURCE DEST`. For several sources or streamed paths use `SOURCES... --to DEST`. |
| Insert | `insert DEST --content TEXT` or `--content-file FILE`. |
| Update | `update PATHS... --scope SCOPE [--old TEXT] --new TEXT`. File inputs use `--old-file` and `--new-file`. |
| Remove | `remove PATHS...` removes each target with its descendants. |
| Change saved state | `apply ID` or `undo ID`. IDs accept a full eight-digit hex value, a unique prefix of 3–7 digits or a position such as `-1`. |
| List or prune history | `status` lists newest first. `gc --older-than 7d` removes eligible history without changing files. Both default to one workspace and accept `--all`. |
| Start the stdio server | `mcp`. |

**Stream paths or whole steps.** The position of `--from-json` determines the input shape.

- Immediately after `prepare`, supply a nonempty JSON array of operations.
- After `move`, `copy`, `remove` or `update`, supply an array or NDJSON stream of path strings in place of positional paths. Use `--from-lines` for one path per line. This pairs with `query -F plain`.

Only one input in the entire chain can read stdin. A filename of `-` reserves it. Insert and update can read piped text implicitly when no content or replacement was supplied.

## Choose what jq controls

| Position | Meaning |
| - | - |
| `query -s EXPR` | Select results from a node or edit. Bind variables with `--arg NAME TEXT` or `--argjson NAME JSON`. |
| `prepare copy ... -s EXPR` | Generate text from each source in order. |
| `prepare insert ...` or `prepare update ...` with `--from PATH -s EXPR` | Generate the content or replacement from a separate draft node. |
| `prepare ... --result EXPR` | Select what to review after all steps. The saved edit still contains every change. |

`-s` is short for `--select`. On query or prepare, `--max-lines N` controls the [review excerpt per file](jq.md#edit-fields).

## Shared options and exceptions

| Option | Applies to | Decision |
| - | - | - |
| `-W`, `--workspace PATH` | Global | Override `MCP_WORKSPACE_ROOT` and the current directory. |
| `--error-format json`, `--color never` | Global | Request structured errors or disable ANSI color. |
| `-I`, `--no-ignore` and `-E`, `--exclude GLOB` | Query | Disable ignore rules or repeat exclusions. `.git/` stays excluded. |
| `--include-ignored GLOB` | Each prepare step | Include matching ignored entries in discovery and link scans. |
| `--before HEADING` | Move, copy, insert | Place under the destination parent before this sibling. |
| `--no-repair-links` | Move, copy, insert, heading update | Leave automatic link repairs out of this step. |
| `--unique`, `--before-context`, `--after-context` | Update with `--old` except `file_link` | Require one match. Either context flag implies uniqueness. |
| `--limit N` | Query, status | Limit results. Only status accepts `-n` and uses `0` for all retained edits. |

## Choose output for the next command

- With `-F` or `--format`, choose `plain` for one line per string, `raw` for one exact string, `ndjson` for a stream of values or `table` for flat records.
- Choose `json` to retain the edit ID and warnings with the results. A live query returns an array. Without an explicit format, selections use JSON in a terminal and NDJSON in a pipe.
- Use `text` for unfiltered human reviews. Use `patch` on an unfiltered preparation or bare ID to export the complete diff. After apply that diff describes undo.
- Choose one query assertion. `-e` (`--exit-status`) exits 3 on no results. `--fail-if-any` exits 4 on a match. An incomplete audit exits 5 unless a match triggered 4. Check stderr for skipped paths.
