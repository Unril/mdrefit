# Project Atlas

Project Atlas keeps a small collection of connected notes.

Start with [Setup](docs/setup.md#install), then read the [guide](docs/guide.md).

See the [index][index] for the full collection.

[index]: docs/index.md

## How Atlas works

Atlas organizes small notes around projects. Each note has a clear subject and can point to related material without copying it.

```mermaid
flowchart LR
    accTitle: Atlas note flow
    accDescr: A note is drafted, reviewed, and published.
    draft[Draft] --> review[Review] --> publish[Publish]
```

## Explore

| Area | Purpose |
| --- | --- |
| [Concepts](docs/concepts/index.md) | Explain the model |
| [Tutorials](docs/tutorials/index.md) | Walk through common tasks |
| [Reference](docs/reference/index.md) | Describe fields and checks |

The [sample inventory](notes/inventory.txt) shows a small collection in plain text.

The [teal PNG](assets/teal.png) and [amber JPEG](assets/amber.jpg) are local color samples. The [example gallery](https://example.com/gallery) uses a remote thumbnail.

![Gallery thumbnail](https://example.com/example.jpg)

> Keep a note focused enough that its title describes the whole page.

## Working conventions

- Use one heading for each topic.
- Link to the source of a decision.
- Review links when a note moves.
  - Keep the link text meaningful.
  - Check the destination after the move.

See [decisions](notes/decisions.md) for the reasoning behind these conventions.
