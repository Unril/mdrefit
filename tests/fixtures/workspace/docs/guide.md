# Guide

Use this guide to explore Project Atlas.

## First steps

Complete [Setup](setup.md#install).

## Next steps

Read [Operations](operations.md).

## Finding information

The [index](index.md) groups pages by purpose. Concepts explain the model, while tutorials give a sequence of actions.

Use the [glossary](../notes/glossary.md) when a term is unfamiliar. The [sample inventory](../notes/inventory.txt) lists the example collection.

## A typical session

1. Pick a project from the inventory.
2. Read its linked notes.
3. Add a short note when you discover a missing detail.
4. Review the links before sharing it.

```mermaid
sequenceDiagram
    accTitle: Reading an Atlas note
    accDescr: A reader selects a project and opens a related note.
    actor Reader
    participant Index
    participant Note
    Reader->>Index: Choose project
    Index-->>Reader: List related notes
    Reader->>Note: Open note
    Note-->>Reader: Show content and links
```

## Color samples

| Source | Swatch |
| --- | --- |
| Local PNG | ![Teal](../assets/teal.png) |
| Local JPEG | ![Amber](../assets/amber.jpg) |
| [Online palette](https://example.com/palette) | ![Remote sample](https://example.com/example.png) |

## Before sharing

- [ ] Give the note a descriptive title.
- [ ] Check each local link.
- [ ] Include enough context for another reader.

> A link should explain where it leads, even when read outside its sentence.
