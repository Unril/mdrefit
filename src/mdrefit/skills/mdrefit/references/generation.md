# Generate Markdown indexes and linked content

- `md_link` Link to the input. Document and section queries use local fragments for sections and workspace-relative document paths. Directory queries use paths relative to the selected directory. Generated edits use the receiving document.
- `md_link_from($origin)` Override the origin with a document, a directory ending in `/`, `"."` for workspace-relative paths or `"/"` for site-root paths.
- `toc` List all headings below the input as linked Markdown bullets. On a section, start with its children. On a directory, link relative to the selected directory.
- `toc($depth)` List headings within `$depth` steps of the input. A document's top headings are one step from the document and two from its directory.
- `toc($from_depth; $to_depth)` Include headings at relative depths `$from_depth` through `$to_depth`, inclusive. Each listed ancestor adds two spaces of indentation.

## Generate content

Preview a TOC up to three steps below the document. `.changes[].after` shows the entire updated file, including unchanged text. Review the full edit using the ID on stderr.

```sh
mdrefit prepare insert index.md --from guide.md -s 'toc(3)' --result '.changes[].after' -F raw
```

Refresh an existing Contents section from other files' H2s. `md_link` emits a complete Markdown link relative to the receiving file.

```sh
mdrefit prepare update 'docs/index.md/# Index/## Contents' --scope body --from docs -s '(traverse | sections | select(.level == 2 and .document != "docs/index.md") | "- " + md_link), ""' --result '.changes[].after' -F raw
```

For insert and update, pair `--from ROOT` with `-s EXPR` instead of literal text. For `copy SOURCE DEST -s EXPR`, each source supplies its own root.

In MCP, put `{"root":"guide.md","select":"toc(3)"}` in `content` (insert) or `new` (update). For copy, set `select` on the operation.

Strings join with LF. Emit a final empty string as above to end a nonempty list with LF. Empty streams fail across insert, copy and update. Emit `""` alone to clear text or produce empty text.
