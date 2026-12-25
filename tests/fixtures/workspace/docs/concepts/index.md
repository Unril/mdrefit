# Concepts

Learn about [projects](projects.md) and [notes](notes.md).

## The model

A project gives related work a name. Notes capture individual facts, decisions, or procedures associated with that work.

```mermaid
flowchart LR
    accTitle: Atlas concepts
    accDescr: Projects group notes, which link to supporting material.
    project[Project] --> note[Note] --> source[Source]
```

## Choose a page

| Question | Page |
| --- | --- |
| What belongs together? | [Projects](projects.md) |
| How are details recorded? | [Notes](notes.md) |
| What does a term mean? | [Glossary](../../notes/glossary.md) |

Start with the model, then try the [first note tutorial](../tutorials/first-note.md).

## Relationships

The model is deliberately small. A project can contain several notes, and one note can link to several other notes when that helps the reader.

Links express context rather than ownership. A note remains readable even when its reader has not visited the pages it references.

## Example questions

- Which project does this note support?
- Can a reader understand its title without opening it?
- Does each link explain why the destination matters?

The [decision record](../../notes/decisions.md) explains why the collection uses relative links.
