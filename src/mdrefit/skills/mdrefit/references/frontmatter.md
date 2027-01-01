# Query frontmatter

Which documents have frontmatter and what keys do they use?

```text
traverse_fs | documents
| select(.frontmatter != null)
| {path, keys: (.frontmatter | keys)}
```

- `frontmatter` Emit the parsed mapping for each document with valid mapping frontmatter. Skip other inputs, including frontmatter block nodes.

`.frontmatter` is a parsed YAML/TOML object or `null` for missing, invalid or non-mapping data. Filter on the field to retain the document. The `frontmatter` helper emits only the object.
