# mdrefit CLI

Put global flags (`-W PATH`, `--error-format json`, `--color never`) before the command. For step flags use `mdrefit prepare update --help` or the corresponding step.

## Query

See the [mdrefit jq reference](mdrefit-jq.md) for selectors and result fields.

`mdrefit query [ROOT] -s 'EXPR'` runs jq on one node or edit. Bind `$name` with `--arg name TEXT` or `--argjson name JSON`. Use `-s tree` for a terminal outline or `-s 'traverse | sections | .path'` for reusable paths.

`--limit N` caps results. Omit it for all results. Only MCP supports pagination. Repeat `-E GLOB` to exclude workspace-relative matches. `-I` bypasses `.gitignore`. `.git/` stays excluded.

## Prepare one or more steps

- `mdrefit prepare move SOURCE DEST` or `mdrefit prepare move SOURCES... --to DEST`. Same for `copy`.
- `mdrefit prepare insert DEST --content TEXT` or `--content-file FILE`.
- `mdrefit prepare update PATH... --scope SCOPE --old TEXT --new TEXT`. File equivalents are `--old-file` and `--new-file`. See [scopes and whole replacements](editing.md#choose-the-update-scope).
- `mdrefit prepare remove PATH...`. Check backlinks first. Removal can leave broken links.

Join steps with a standalone `+`. Quoting `'+'` still separates steps. Use `--content=+` or `--new=+` for literal text. Alternatively `mdrefit prepare --from-json FILE` takes a nonempty array of operation objects.

## Pass query results as paths

Use a fresh output file. Run the query first. Only on exit 0, inspect the paths and run the second command. Input files resolve from the shell's working directory, even with `-W`.

```sh
mdrefit query docs --arg status draft -s 'traverse_fs | documents | select(.frontmatter.status == $status) | .path' -F ndjson -e > paths.ndjson
mdrefit prepare update --from-json paths.ndjson --scope prose --old OldTool --new NewTool --unique
```

Inside `move`, `copy`, `remove` or `update`, `--from-json FILE` reads a path array or NDJSON strings. For `-F text` use `--from-lines FILE`. Transfers need `--to DEST`. Only one input across all steps may consume stdin (`-`), including implicit piped insert or replacement text.

## Route jq and output

Use `mdrefit query guide.md -s '.all_code_blocks[]' -F table` to locate examples. For [code extraction](mdrefit-jq.md#nodes), select one `.code` with `-F raw`. Check the query's exit status before trusting a downstream checker that may accept empty stdin.

In `prepare`, `-s` generates text. `--result` selects from the review without changing the edit.

Terminals default to text, pipes and files to NDJSON. Terminal `text` previews summary fields and formatted output; use `-F json`, `-F ndjson`, `-F raw` or explicit field selection for complete or exact values. Use `-F raw` for one complete scalar without an added newline, `-F table` for object rows and `-F patch` for a complete unfiltered edit.

`-F json` returns an array for live queries and an object for saved edits, including `ID/path`. Read selected edit values from `.items`. Selected text and NDJSON, plus `raw`, `table`, `patch` and full saved-review `text`, send the edit ID and warnings to stderr.

## Interpret exit codes

0 includes no-ops. Check diagnostics for I/O or storage failures (1), invalid input (2), conflicts, expired edits or a busy workspace (3), and interrupts (130). A failed export can still leave a saved review. If stderr names one, run `mdrefit query {id} -s '.changes[].path'`.

Choose one query assertion. With `--fail-if-any`, any result returns 4, even if the audit skipped paths. Otherwise skipped paths return 5. On a complete query, `-e` returns 3 for zero results. Check diagnostics before treating 3 as an empty selection.
