# Query and retarget links

## Retarget a closing definition

Inspect `guide.md/@references` with `.resolved_links[] | {label, target, resolved, status}`. Pass nonempty workspace-relative paths to `file_link` even when the written target starts with `../`. This preserves query strings and fragments. Omit context and uniqueness flags. In MCP, omit `repair_links` for this update.

```sh
mdrefit prepare update guide.md/@references --scope file_link --old docs/api.md --new docs/sdk.md
```

Insert new definitions with document-relative targets. Identical definitions are skipped, conflicting targets rejected. Check remaining uses before removal.
