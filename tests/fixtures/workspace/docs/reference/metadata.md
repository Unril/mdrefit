# Metadata

Metadata can describe a note. See [configuration](configuration.md).

## Purpose

Metadata gives tools and readers a compact summary of a page. The body remains the source for the full explanation.

## Common fields

- `title` identifies the subject.
- `status` indicates whether a note is ready for readers.

## Examples

The [configuration reference](configuration.md#example) shows a YAML block. A note may also omit frontmatter when its heading and content provide enough context.

> Add fields only when they help a reader or a tool make a decision.

## Placement

When present, YAML frontmatter appears at the start of a Markdown file, before its first heading. Delimiter lines mark its beginning and end.

```yaml
title: Review notes
status: draft
```

## Review questions

- Does the title match the page's actual subject?
- Does the status describe the current state?
- Would a reader understand the page without the metadata?

The [configuration reference](configuration.md) lists the example values used in this collection.
