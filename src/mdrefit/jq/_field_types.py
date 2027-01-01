"""Generated from docs-source/jq/types.yaml by just docs."""

NODE = {
    "all_code_blocks": "code_block[]",
    "audit": "audit",
    "backlinks": "link[]",
    "body": "string",
    "body_end": "integer or null",
    "body_start": "integer or null",
    "bom": "boolean",
    "children": "node[]",
    "code_blocks": "code_block[]",
    "content": "string",
    "depth": "integer",
    "depth_fs": "integer",
    "depth_h": "integer",
    "document": "string",
    "end_line": "integer",
    "final_newline": "boolean",
    "frontmatter": "object or null",
    "heading_style": "string or null",
    "kind": "string",
    "level": "integer",
    "line": "integer",
    "links": "link[]",
    "n_bytes": "integer",
    "n_chars": "integer",
    "n_lines": "integer",
    "name": "string",
    "newline": "string or null",
    "occurrence": "integer",
    "parent": "string",
    "path": "string",
    "raw": "string",
    "resolved_links": "link[]",
    "slug": "string",
    "stem": "string",
    "suffix": "string",
    "title": "string",
}

CODE_BLOCK = {
    "body": "string",
    "code": "string",
    "end_line": "integer",
    "frontmatter": "object or null",
    "info": "string",
    "lang": "string or null",
    "line": "integer",
    "path": "string",
}

LINK = {
    "document": "string",
    "fragment": "string or null",
    "kind": "string",
    "label": "string",
    "line": "integer",
    "resolved": "string or null",
    "source": "string",
    "status": "string",
    "target": "string",
}

AUDIT = {
    "broken": "link[]",
    "excluded": "string[]",
    "scanned": "integer",
    "skipped": "string[]",
    "total": "integer",
}

EDIT = {
    "changes": "change[]",
    "diff": "string",
    "edit_id": "string",
    "mode": "string",
    "operations": "string[]",
    "stats": "stats",
    "status": "string",
    "trimmed": "string",
    "warnings": "string[]",
}

STATS = {
    "added": "integer",
    "deleted": "integer",
    "modified": "integer",
    "moved": "integer",
}

CHANGE = {
    "action": "string",
    "added": "integer",
    "after": "string or null",
    "before": "string or null",
    "derived": "boolean",
    "diff": "string",
    "old_path": "string",
    "operations": "string[]",
    "path": "string",
    "removed": "integer",
    "trimmed": "string",
}
