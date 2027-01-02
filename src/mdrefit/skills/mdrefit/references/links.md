# Query and retarget links

Pass the selector to MCP `query(root=..., select=...)` or `mdrefit query ROOT -s 'EXPR'`. `traverse | .resolved_links[]?` emits one record per link, including images and definitions, from the entire input directory, document or section.

Which local targets exist even if a fragment is broken?

```text
[traverse | .resolved_links[]?
 | select(.status == "ok" or .status == "broken_fragment")
 | .resolved] | unique[]
```

Which links are broken? `.audit.broken[] | {source, line, target, status}`

- `broken` Keep links with status `broken_file` or `broken_fragment`.

`.source` is the owning node, `.document` its file and `.target` the destination as written. For existing local targets keep `.status` values `ok` and `broken_fragment`. Both retain the workspace path in `.resolved`, without the fragment. `broken_file` and `external` have null paths. `skipped` means unverified and retains `.resolved` when a workspace path was parsed.

- **Link** `.source` `.document` `.label` `.target` `.fragment` `.kind` `.line` `.resolved` `.status`

`.links[]` and `.resolved_links[]` are outgoing from this node only. Use `traverse | .resolved_links[]? | broken` across a subtree. `.backlinks[]` matches the exact target. Use `traverse | .backlinks[]` to include links to descendants.

Only `.md` counts as Markdown. Test `ascii_downcase | endswith(".md")` on each resolved path, preserving its original spelling in the output. Filter before collecting. Use `[EXPR] | unique[]` to emit distinct values separately.

- **Audit** `.broken` `.scanned` `.excluded` `.skipped` `.total`

Read `.audit | {total, scanned, excluded, skipped}` for coverage. `.total` counts broken occurrences before filtering or paging. `.excluded` lists ignored paths. Nonempty `.skipped` means incomplete, even at zero. For all unchecked paths, page through `.audit.skipped[]`.

## Retarget a closing definition

Inspect `guide.md/@references` with `.resolved_links[] | {label, target, resolved, status}`. Pass nonempty workspace-relative paths to `file_link` even when the written target starts with `../`. This preserves query strings and fragments. Omit context and uniqueness flags. Omit `repair_links` / `--no-repair-links` for this update.

```sh
mdrefit prepare update guide.md/@references --scope file_link --old docs/api.md --new docs/sdk.md
```

Insert new definitions with document-relative targets. Identical definitions are skipped, conflicting targets rejected. Check remaining uses before removal.
