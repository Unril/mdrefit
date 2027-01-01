# Edit Markdown and recover reviews

Join CLI steps with `+` or pass one ordered `operations` array to MCP `prepare_edit`. Each step sees earlier changes. The outer `select` filters the review like CLI `--result`.

## Rename, merge or reorder

Check the destination before `move` or `copy`. Use `copy` to keep the source or import from outside the workspace. One `move` handles a merge or extraction, source removal and link repair together. Inspect its preview before requesting more context.

- Vacant file path → rename or create. Existing directory → keep each basename, or derive `<slug>.md` for an extracted section.
- Existing Markdown document → append before closing definitions and merge frontmatter. Incoming top-level keys win. YAML and TOML cannot merge. Appended headings keep their levels, so check nesting.
- Heading → place as a direct child. `--before` accepts a sibling segment or a full address like `guide.md#tests` under the destination. Levels may shift to fit.

To extract a section, use its current slug or full path as the source and a vacant file as the destination, e.g. `mdrefit prepare move 'guide.md#tests' tests.md`. A fragment must resolve to an existing section. If the destination is a new section, give its full heading path.

Move two files into an existing directory, then rename a heading at its new path.

```sh
mdrefit prepare move intro.md guide.md --to docs + update 'docs/intro.md/# Intro' --scope heading --new '# Start'
```

Reorder a section, or insert one from stdin (replace `-` with a filename). Start inserted text with the heading, including when generating it with jq. A blank line before it belongs to the preceding body. The `-F raw` examples assume one changed file. Omit `--result` and `-F raw` for a full review when other files may change.

```sh
mdrefit prepare move 'guide.md/# Guide/## Tests' 'guide.md/# Guide' --before '## Release'
mdrefit prepare insert 'guide.md/# Guide' --before '## Release' --content-file - --result '.changes[].after' -F raw
```

For a complete new document, insert at a vacant Markdown path. For frontmatter, insert the YAML or TOML interior at `file.md/@frontmatter.yaml` or `file.md/@frontmatter.toml`.

Moves, copies, insertions and heading updates repair inbound links and rebase relative links by default. Check warnings for ignored files. Use `--include-ignored GLOB` to include them in scans or `--no-repair-links` to disable repairs.

Before removal, check incoming links to the whole subtree with `traverse | .backlinks[] | {source, line, target}`.

## Choose the update scope

Literal updates replace all eligible matches. Every path must match. CLI `--unique` or either context flag (`--before-context TEXT`, `--after-context TEXT`) requires exactly one match per path. Omit `--old` (MCP `old`) only for whole replacements, without context or uniqueness flags.

- `prose` requires old text. Searches across sections, includes link labels, skips headings, code and destinations.
- `heading` matches title text. Without `old`, supply the heading including level markers.
- `body` targets the preamble, direct section text, frontmatter interior or closing definitions.
- `all` includes code and descendants. Sections require old text. Target `@frontmatter.yaml` or `@frontmatter.toml` separately.
- For `file_link`, follow [link retargeting](links.md).

MCP `patch` targets a document after frontmatter, a direct section body or `@references`. Send only V4A hunks starting with `@@`. Omit file headers, line numbers and patch wrappers.

To append a section after a final paragraph ending in `Run tests.` and a single LF, add the separator and insert the section in one `prepare_edit` call.

```json
{
  "operations": [
    { "op": "patch", "path": "guide.md/# Guide/## Tests", "patch": "@@\n Run tests.\n+\n" },
    { "op": "insert", "destination": "guide.md/# Guide", "content": "## Release\n\nShip it.\n" }
  ]
}
```

## Review and recover

Review `mdrefit query {id} -s '.changes[] | {path, old_path, derived, operations, trimmed}'`. Inspect `operations` for repairs even in files you edited directly. `--max-lines N` adjusts `.trimmed` excerpts. Export the entire diff with `mdrefit query {id} -F patch`. Audit the draft with `mdrefit query {id}/. -s '.audit.broken[]'`.

Page MCP results in the same workspace until `next_skip` is null.

- After `prepare_edit`, use `query(root=edit_id, select=outer_select, skip=next_skip)`. Omit `select` if absent. Never prepare again to paginate.
- After `query`, repeat with `skip=next_skip`. Expand edit shorthand to the full ID, preserving any path suffix.
- For items over 32 KiB, select smaller fields or emit array members with `.[]`. Lowering `limit` cannot split one item.

Recover IDs with `mdrefit status -n 0`. After apply, the ID previews undo and `ID/path` reads the verified applied state. Undo on a pending edit only marks it undone.

On conflict, inspect live files before revising. On `EDIT_INCOMPLETE`, stop retrying that ID. Wait for writes to finish. Preserve the error and report `uncertain_paths`. Check those files (all affected files if empty) against the intended result. Prepare only remaining changes.
