# Lazy field access with purejq

A filter such as `select(.kind == "section" and .level == 2) | .resolved_links` needs link data only for matching sections. For streaming outline queries, mdrefit can run the selection first and compute links only for the records it passes. Both stages receive ordinary Python dictionaries.

See [how fields load today](#how-mdrefit-runs-a-query-today), [three ways to defer a lookup](#read-six-books-and-load-three-titles) and [nested object experiments](#nested-objects-and-change-selection). The experiments cover recursive children, one-pass iterators, whole-object comparisons and staged diff rendering.

## How mdrefit runs a query today

The [selection compiler](../src/mdrefit/query_select.py) inspects the parsed expression to discover which fields outline and change queries read. The [query engine](../src/mdrefit/query.py) supplies those fields to jq. Other views choose their own inputs. The [loading rules](./architecture-contracts.md#query-field-loading) cover content, links, frontmatter and line spans.

For a saved edit, `select(.path == "b.md") | [.diff, .diff]` renders one diff even if the edit changes hundreds of files. [Review](../src/mdrefit/domain/preview.py) provides a single loader per row for requested diffs and line counts. [LazyRecord](../src/mdrefit/jq/records.py) exposes the keys immediately and caches the values together on first access. Returning the whole row also loads them. The query engine exports ordinary JSON values for the returned page, including rows nested in arrays or objects.

The fields an outline filter reads determine when mdrefit resolves links.

- `select(.level == 2) | .path` returns each H2's path without reading links.
- `select(.title == $title) | .links[].target` reads destinations as written without resolving them.
- `select(.level == 2) | {path, resolved_links}` resolves links only for matching sections, including links in their descendants.
- `select(.resolved_links[0].status == "ok") | .path` resolves links before selection because the predicate checks a link's status.
- `.` resolves links before evaluation because the filter can see the entire record.

For a leading `select(P) | R`, the planner can defer fields requested by the projection `R` that the predicate `P` cannot read. For example, `select(.level == 2) | .body` reads only the direct text of matching sections. The planner checks that parsing the text on each side of the first pipe reproduces both operands of the original syntax tree. A quoted or nested pipe can defeat this shortcut. In that case the full program runs unchanged. Unknown predicates request all fields. Slurp always runs one program on the collected array.

Each stage compiles once and receives the same variables. A predicate can emit the same record more than once. The engine enriches the record on its first match and runs the projection for every match. Pagination counts projected values, so it may read one extra match to detect another page.

### Sharing work between sections

The outline reads the source and recognizes frontmatter fences. Heading discovery needs CommonMark blocks. It can skip YAML and TOML decoding, inline formatting and subtree reconstruction. The document and metadata node share one mapping if requested. A section's `body` spans the text between its heading and its first child or the next section. Its `content` begins at the heading and extends through all descendants. Both use the same source offsets.

The first matching range triggers a scan of link syntax in the parsed document. A binary search locates the destinations inside the range. Only `resolved_links` and resolved link views need targets. Resolve each occurrence once per document traversal, even when the document, a parent heading and a child heading all match. Each result keeps the owning `document` and uses the selected node as its `source`. Multiple links on one line remain distinct. The scan retains the anchor set for later links back to a parsed document.

Use [Markdown functions](./query-and-preview.md#generate-a-contents-list) to format selected nodes without loading target links or decoding metadata. The syntax and link scan objects use slotted `attrs.frozen` values with `cached_property` for immutable computations. Keep caches that span paths scoped to the current traversal. Queries use the same preamble, section and closing definition ranges as edits without building the editable tree. Only editing and inline fields require the full inline parse.

This saves target reads and resolution work. The engine still reads the source to discover headings. A target referenced only from rejected ranges contributes no target diagnostics. Use the `broken_links` view for a complete audit.

### Performance on selective and broad queries

The local benchmark used eight in-memory Markdown documents, each with 100 nested section pairs and two links per pair. One link targeted a local heading and the other targeted the next document. Each row compares the same query with eager and deferred loading. A leading jq comment containing a pipe forced the eager fallback. Both paths returned identical pages.

| Selection | Target resolutions, eager -> deferred | Median time, eager -> deferred |
| - | - | - |
| One section per document | 1,600 -> 16 | 632 -> 550 ms |
| Same filter, limit one | 400 -> 4 | 146 -> 127 ms |
| One section in one named document | 1,600 -> 2 | 593 -> 218 ms |
| All level-three sections | 1,600 -> 1,600 | 614 -> 576 ms |
| All sections, including parents | 1,600 -> 1,600 | 604 -> 589 ms |

Times are medians of five alternating runs per path. Small differences for broad selections varied across runs. The stable result is the amount of work skipped. Selecting every parent and child still resolves each link only once. Resolution counts measure calls to the target resolver, including cache hits.

### Adding a computed field

1. Define which node kinds expose the field and how it appears in the [node record](./query-and-preview.md#node-fields). Keep absent keys distinct from empty strings and arrays.
2. Put the name in `OUTLINE_FIELDS` in output order for `keys_unsorted`. In `query.py`, use `_DOCUMENT_FIELDS` for fields that open a document at depth zero and `_COMPUTED_FIELDS` for section-only fields such as `slug`. Include the name in `_INLINE_FIELDS` if it needs inline tokens.
3. Cache document-wide work on `_DocumentFields`. Compute the node's value in `_Row._computed`. The projection reuses values from the predicate.
4. Test the field in a predicate, in a projection after a rejected record and in a whole-record query. Check depth zero and overlapping ranges when they can share work.

## Read six books and load three titles

**Selection determines when work starts. Caching determines whether it repeats.** These three standalone experiments run `select(.pages > 100) | .title`. The book key stands in for a document address. Looking up a title stands in for parsing metadata or resolving links.

| Case | What triggers a title lookup? | What reaches jq? |
| - | - | - |
| [attrs](#attrs-with-explicit-projection) | Reading the property to build the projection | Plain dictionaries |
| [Pydantic](#pydantic-with-selective-serialization) | Including the computed field in a dump or reading it directly | Plain dictionaries |
| [Dictionary subclass](#letting-jq-request-a-field) | A dictionary operation that needs the value | A custom object with [comparison limitations](#whole-object-comparison-in-purejq-031) |

Run the Python blocks in order in one interpreter. The examples were checked with CPython 3.15.3, [purejq 0.3.1](https://pypi.org/project/purejq/0.3.1/), attrs 26.1.0 and Pydantic 2.14.4. The `loaded` list records every call to the lookup function.

```py
from dataclasses import dataclass
from functools import cached_property

import purejq


@dataclass(frozen=True)
class Book:
    """Keep the cheap metadata separate from the title lookup."""

    key: str
    topic: str
    pages: int


BOOKS = (
    Book("basics", "code", 120),
    Book("sky", "space", 80),
    Book("patterns", "code", 240),
    Book("ocean", "nature", 100),
    Book("space", "space", 180),
    Book("birds", "nature", 64),
)
TITLES = {
    "basics": "Python Basics",
    "sky": "Night Sky",
    "patterns": "Python Patterns",
    "ocean": "Ocean Life",
    "space": "Deep Space",
    "birds": "Garden Birds",
}
loaded: list[str] = []


def lookup_title(key: str) -> str:
    loaded.append(key)
    return TITLES[key]


choose = purejq.compile("select(.pages > 100)")
project = purejq.compile(".title")
expected_keys = ["basics", "patterns", "space"]
expected_titles = ["Python Basics", "Python Patterns", "Deep Space"]
```

### attrs with explicit projection

[attrs supports cached properties on slotted classes](https://www.attrs.org/en/stable/how-does-it-work.html#cached-properties-on-slotted-classes). Here `@attrs.frozen` keeps the book reference fixed. The first read of `title` fills a slot on that instance. Only matching books reach that read, and the second read in the assertion reuses the result.

```py
import attrs


@attrs.frozen(kw_only=True)
class BookFields:
    book: Book

    @cached_property
    def title(self) -> str:
        return lookup_title(self.book.key)


loaded.clear()
selected_titles: list[object] = []
for book in BOOKS:
    fields = BookFields(book=book)
    for _ in choose.run({"pages": book.pages}):
        selected_titles.extend(project.run({"title": fields.title}))
        assert fields.title == TITLES[book.key]
        assert not hasattr(fields, "__dict__")
        assert "title" not in attrs.asdict(fields)

assert selected_titles == expected_titles
assert loaded == expected_keys
```

`attrs.asdict` exports the declared `book` field and omits the cached property even after a lookup. Explicit projection exposes only `title` to the second stage. The cache lasts for one `BookFields` instance. In mdrefit, a value shared by a document and its sections needs a cache that lives for the full document traversal.

### Pydantic with selective serialization

[Pydantic computed fields](https://pydantic.dev/docs/validation/latest/concepts/fields/#the-computed_field-decorator) participate in serialization and the output schema. Here `@cached_property` caches the title, `@computed_field(repr=False)` keeps it out of the model's representation, and [`include`](https://pydantic.dev/docs/validation/latest/concepts/serialization/#field-inclusion-and-exclusion) selects the keys for each jq stage. The lookup key stays out of every dump.

```py
from pydantic import BaseModel, Field, computed_field


class BookOutput(BaseModel, frozen=True):
    key: str = Field(exclude=True, repr=False)
    pages: int

    @computed_field(repr=False)
    @cached_property
    def title(self) -> str:
        return lookup_title(self.key)


loaded.clear()
selected_titles.clear()
for book in BOOKS:
    output = BookOutput(key=book.key, pages=book.pages)
    for _ in choose.run(output.model_dump(include={"pages"})):
        selected_titles.extend(project.run(output.model_dump(include={"title"})))
        assert output.title == TITLES[book.key]

assert selected_titles == expected_titles
assert loaded == expected_keys
```

An unrestricted dump computes the title even for an 80-page book that the query would skip. Filtering the resulting dictionary afterwards would be too late.

```py
loaded.clear()
short_book = BookOutput(key="sky", pages=80)
assert "title" not in repr(short_book)
assert short_book.model_dump(include={"pages"}) == {"pages": 80}
assert loaded == []
assert short_book.model_dump() == {"pages": 80, "title": "Night Sky"}
assert loaded == ["sky"]
```

Both experiments produce the same three titles with three lookups. mdrefit uses attrs for the shared source and explicit dictionaries for jq. This keeps one serialization path and avoids constructing and validating another model per node. Pydantic still owns validation at the MCP boundary.

### Letting jq request a field

The third experiment passes one dictionary subclass to the entire jq program. It uses `inputs` to pull books from a Python iterator. mdrefit normally supplies one plain record per call.

```py
class LazyRecord(dict[str, object]):
    """Give jq a fixed set of keys while deferring selected cached properties."""

    __hash__ = None

    def __init__(self, *lazy: str, **fields: object):
        super().__init__(dict.fromkeys(lazy), **fields)
        self._lazy = lazy

    def __getitem__(self, key: str) -> object:
        if key in self._lazy:
            return getattr(self, key)
        return super().__getitem__(key)

    def get(self, key: str, default: object = None) -> object:
        if key in self._lazy:
            return self[key]
        return super().get(key, default)

    def _materialize(self) -> None:
        for key in self._lazy:
            self[key] = getattr(self, key)

    def values(self):
        self._materialize()
        return super().values()

    def items(self):
        self._materialize()
        return super().items()

    def __iter__(self):
        # Force dict(record) to use key lookup instead of copying raw CPython slots.
        return super().__iter__()

    def __eq__(self, other: object) -> bool:
        self._materialize()
        if isinstance(other, LazyRecord):
            other._materialize()
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other


class BookRecord(LazyRecord):
    """Expose book metadata immediately and look up the title on first access."""

    def __init__(self, book: Book):
        super().__init__("title", topic=book.topic, pages=book.pages)
        self.book = book

    @cached_property
    def title(self) -> str:
        return lookup_title(self.book.key)


loaded.clear()
long_titles = purejq.compile("inputs | select(.pages > 100) | .title")
titles = long_titles.run(inputs=map(BookRecord, BOOKS))
assert loaded == []
assert next(titles) == "Python Basics"
assert loaded == ["basics"]
assert next(titles) == "Python Patterns"
assert loaded == ["basics", "patterns"]
assert list(titles) == ["Deep Space"]
assert loaded == expected_keys
```

The first `next` reads one book. The second skips the 80-page book without fetching its title. The 100-page book fails the strict comparison. Exhausting the iterator also visits the 64-page book. Only three of the six records ever request a title.

In the per-record form, `run` can emit zero, one or many values for each input.

```py
loaded.clear()
program = purejq.compile("select(.pages > 100) | .title")
titles = (title for book in BOOKS for title in program.run(BookRecord(book)))
assert list(titles) == expected_titles
assert loaded == expected_keys
```

## Which dictionary operations force a lookup?

`LazyRecord` registers deferred names explicitly. A lookup of `.book` therefore cannot expose the internal book attribute. [Python's `cached_property`](https://docs.python.org/3/library/functools.html#functools.cached_property) stores the first result on the instance, including `None`. Key presence is independent of that cached value. Each check starts with a fresh record so an earlier lookup cannot hide a bypass.

| Expression or operation | Observed behavior |
| - | - |
| `.pages`, `.missing`, `keys`, `length`, `has("title")` | No title lookup. The key exists from construction. |
| `.title`, `.["title"]`, `getpath(["title"])` | Fetch the title through `get` or indexing. |
| `[.title, .title]`, `{title, pages}`, destructuring | Fetch once per record. |
| `.[]`, `to_entries`, `tojson`, `tostream` | Value iteration or encoding needs the title. |
| `. + {extra: true}`, `.pages += 1`, `del(.topic)` | Copying the object also loads the title. |
| `.` | Returns the original record. Encoding it requests its values. |

```py
book = BOOKS[0]
eager = {"title": "Python Basics", "topic": "code", "pages": 120}
loaded.clear()
assert purejq.first("keys", BookRecord(book)) == ["pages", "title", "topic"]
assert loaded == []
assert purejq.first("[.title, .title]", BookRecord(book)) == ["Python Basics"] * 2
assert loaded == ["basics"]

loaded.clear()
result = purejq.first(".", BookRecord(book))
assert loaded == []
assert purejq.encode(result) == purejq.encode(eager)
assert loaded == ["basics"]
assert dict(BookRecord(book)) == eager
assert BookRecord(book).copy() == eager
```

The `__iter__` override keeps CPython from copying raw dictionary slots in this example. The equality methods populate those slots before Python compares records. The same wrapper supports multiple fields, including a real JSON null.

```py
class Details(LazyRecord):
    @cached_property
    def note(self) -> None:
        loaded.append("note")

    @cached_property
    def rating(self) -> int:
        loaded.append("rating")
        return 5


loaded.clear()
details = Details("note", "rating")
assert purejq.first('[has("note"), has("absent"), .note, .note]', details) == [
    True,
    False,
    None,
    None,
]
assert loaded == ["note"]
assert dict(details) == {"note": None, "rating": 5}
assert loaded == ["note", "rating"]
```

This example treats records as read-only inputs. Python's `repr(record)`, `dict.get(record, "title")`, `pop` and `setdefault` can see the raw placeholder before materialization. A jq update such as `.pages += 1` copies the input first. In-place Python mutations can leave attributes and dictionary slots inconsistent.

## Whole-object comparison in purejq 0.3.1

The [comparison code](https://github.com/adam2go/purejq/blob/main/src/purejq/ops.py#L46-L104) ranks values by exact Python type. Even an empty subclass of `dict` can raise `KeyError` on `. == {}`, `sort`, `unique` or `group_by(.)`. Overriding Python equality cannot fix that lookup.

`sort_by(.pages)` compares numeric keys. For whole-object comparison, `dict(record)` loads all fields. The following example preserves lazy access by assigning the concrete subclass the same rank as `dict` within the `with` block.

```py
from unittest.mock import patch

import purejq.ops as ops

ranks = ops._RANKS
with patch.dict(ranks, {BookRecord: ranks[dict]}):
    loaded.clear()
    record = BookRecord(book)
    assert purejq.first(". == {}", record) is False
    assert purejq.first("[., {}] | sort | map(keys)", record) == [[], sorted(eager)]
    assert purejq.first(
        "sort_by(.pages) | map(.pages)", list(map(BookRecord, BOOKS))
    ) == [64, 80, 100, 120, 180, 240]
    assert loaded == []
    assert purejq.first("[., .] | unique | length", record) == 1
    assert purejq.first("[., .] | group_by(.) | length", record) == 1
    assert loaded == ["basics"]

    records = [BookRecord(book), BookRecord(BOOKS[1]), BookRecord(book)]
    assert purejq.first(".[0] == .[2]", records) is True
    assert purejq.first("sort | map(.pages)", records) == [80, 120, 120]

assert BookRecord not in ranks
```

Different key sets can settle a comparison without reading values. Equal key sets may require comparing every field.

mdrefit [registers one concrete type](../src/mdrefit/jq/_compat.py), `LazyRecord`, when the jq adapter loads. The entry lasts for the interpreter's lifetime. It leaves comparisons for other types unchanged. Remove the registration and its typing stub once the minimum supported purejq release ranks dictionary subclasses correctly.

Of 49 expressions over nested edits and nodes, 12 raised `KeyError` without registration. Registering only a base class left the same failures. Using the single registered record type matched eager JSON in all 49 cases. On the local Python build, a three-key record occupied 192 bytes with either one explicit slot or slotted `attrs` with weak references disabled. The equivalent dictionary occupied 184 bytes. These shallow sizes exclude the loader, captured inputs and values.

## Record streaming and JSON parsing

Lazy records defer field computation. Parsing raw input is a separate cost. For JSON Lines, `inputs | fromjson` decodes one complete line at a time. Stopping early leaves later lines unread.

```py
from io import StringIO

source = StringIO('{"pages":120,"title":"Python Basics"}\ninvalid JSON\n')
first_title = purejq.compile("inputs | fromjson | select(.pages > 100) | .title")
assert first_title.first(inputs=source) == "Python Basics"
assert source.readline() == "invalid JSON\n"
```

For a single JSON array, `fromjson` decodes the whole value. The private CLI helper `purejq.cli._stream_events` can instead tokenize a file in chunks. `fromstream(1 | truncate_stream(inputs))` can rebuild individual object elements from those events. Applying `tostream` to an already decoded array cannot recover the initial parsing cost.

## Nested objects and change selection

Before deferred rendering, a filter that picked one of 100 changed files and read its diff twice produced 100 diffs. The staged experiment rendered one. All four examples returned identical results across the three approaches. The [current implementation](#how-mdrefit-runs-a-query-today) defers the fields directly without splitting the change query.

The experiments use hypothetical jq inputs called `.changes`, `.children` and `.backlinks` to test a nested object model. The current CLI and MCP expose streams of view records as described in [Query and preview](./query-and-preview.md#views-and-scope). A passing expression in an experiment does not imply it is a supported mdrefit command.

### P01. What purejq can evaluate lazily

The [0.3.1 release](https://pypi.org/project/purejq/0.3.1/) identifies the [publishing revision](https://github.com/adam2go/purejq/tree/ca3f7698f2ec28f7897be4741cef6f7db829c098). The local interpreter reported CPython 3.15.3 and purejq 0.3.1. The probes below measured computations and values, not elapsed time, memory, or end-to-end CLI latency.

[Program.run](https://github.com/adam2go/purejq/blob/ca3f7698f2ec28f7897be4741cef6f7db829c098/src/purejq/__init__.py#L33-L39) accepts one input value, an optional iterator and variables. The output is an iterator. The input value still needs jq-compatible types. A Python generator or tuple nested under `.changes` raised `JqError` on iteration. A list of child objects works. Its elements can have deferred fields, but constructing that list still allocates its records.

The nested object probe extended the [lazy dictionary experiment](#letting-jq-request-a-field) with 100 changes and a three-level tree of 40 nodes. Each case used fresh caches and compared the values to an ordinary eager JSON object. The root exposed separately cached changes and stats. Each change had a path, line count and cached diff. Each tree node had three children until depth three, with a cached backlink lookup. The counters tracked construction, lookup and export separately.

| Request | Work observed |
| - | - |
| Edit stats | One stats lookup and zero change records |
| Paths or change count | 100 change records and zero diffs |
| Select one change, return its diff twice | 100 records and one diff |
| Select a missing path | 100 records and zero diffs |
| Sort by a scalar, take five diffs | 100 records and five diffs |
| First change's diff | 100 records and one diff |
| Export the entire edit with `.` | All 100 diffs and statistics |
| Immediate child paths | Four nodes including the root |
| First match at the second level | Seven nodes, two child-list requests |
| Full recursive filter, one matching backlink request | 40 nodes and one backlink field lookup |
| Return the first child as an object | Export forced all 13 nodes in its subtree to load backlink fields |
| Export the whole tree | All 40 nodes loaded their child lists and backlink fields |

The test counted synthetic field evaluations. A backlink field lookup was a stand-in for an index lookup, not a measured workspace scan. The experiment demonstrates why returning a whole object, including via MCP serialization, must have a defined cost. Repeated reads within one expression can reuse cached values.

### P02. Why a transparent lazy dictionary is unsafe

The local [whole-object comparison result](#whole-object-comparison-in-purejq-031) still applies to nested arrays. Field lookup in the [compiler](https://github.com/adam2go/purejq/blob/ca3f7698f2ec28f7897be4741cef6f7db829c098/src/purejq/compiler.py#L201-L225) accepts a dictionary subclass. [Comparison](https://github.com/adam2go/purejq/blob/ca3f7698f2ec28f7897be4741cef6f7db829c098/src/purejq/ops.py#L46-L104) uses exact Python types.

The following valid expressions worked on plain records and raised `KeyError` on the lazy change subclass:

```jq
.changes[0] == {}
.changes | sort
.changes | unique
.changes | group_by(.)
```

Sorting or grouping by a scalar worked. Projecting each value to a plain object before sorting also worked. Converting results after evaluation cannot repair a comparison that already failed inside the interpreter. This is why the adapter needs the [temporary registration](#whole-object-comparison-in-purejq-031). Updating one path can still load extra fields when purejq copies the record.

### P03. A stream and an array have different contracts

The plain-record probe passed 100 dictionaries, one at a time, to `Program.run(inputs=...)` and defined `def changes: inputs;` in the jq program.

- `first(changes | .path)` consumed one of 100 records. A Python iterator is useful for a single pass.
- Reading the helper twice in the same jq program produced counts of 100 and zero. The first call exhausted the iterator. Repeated array access must see the same values.
- Building a complete plain tree up front constructed all 40 nodes even when only three immediate paths were needed. Building only the requested depth or streaming an explicit walk can avoid that expansion.

Array indexing, slicing, `length`, sorting and repeated references rely on repeatable input. Replacing `.changes` or `.children` with `inputs` would change those semantics. A traversal helper defined over `inputs` also consumes the same iterator on its second call. The existing Python traversal works for queries that consume rows independently.

### P04. Staged projection with real change records

The current [Selection compiler](../src/mdrefit/query_select.py) discovers just the top-level `changes` key for both `.changes[].path` and a nested diff filter. It discovers `children` for immediate child paths. The tested recursive expression falls back to all 31 currently known fields. The [existing outline loop](../src/mdrefit/query.py) evaluates a leading predicate against a small record first, then fills the requested output fields only for matching rows. The current change path does not use this split.

The plain-record probe passed seven comparisons with eager output, including whole-record equality and identity. The review probe then used 100 independent one-line Markdown replacements, actual `BatchPreview`, `Review.records`, `query_vfs` and purejq. The table counts each rendered diff once per row, even when the expression reads it twice.

| Selection | Eager nested object | Original change query | Staged prototype |
| - | -: | -: | -: |
| Paths only | 100 | 0 | 0 |
| One path, diff twice | 100 | 100 | 1 |
| Missing path | 100 | 100 | 0 |
| Two paths and diffs | 100 | 100 | 2 |

**Boundary of the result.** The probes supplied the `.changes[]` step and the remaining expression separately. They reused the outline compiler branch for the latter and compared against the full nested expression. They did not implement a general expression rewriter. The real probe isolated selected entries with `replace` only for independent file edits. Production must keep the original review and all entries available for operation notes, derived repairs, totals and both endpoints of a move. Do not construct a new review per match.

### How to reproduce the projection comparison

Create 100 ordered [file previews](../src/mdrefit/domain/changes.py) named `0.md` through `99.md`. Change one line per file from `old N` to `new N`, each ending in LF. Use an empty in-memory workspace, a fresh [review](../src/mdrefit/domain/preview.py) and an empty write set for each run. Count the rows carrying a rendered diff, including rows later rejected by jq.

Run each of these filters in three ways:

```jq
.path
select(.path == "77.md") | [.diff, .diff]
select(.path == "absent.md") | .diff
select(.path == "5.md" or .path == "7.md") | {path, diff}
```

1. **Eager reference.** Populate `changes` with all 100 records including diffs. Pipe `.changes[]` into the filter, for example `.changes[] | .path`, and evaluate the whole expression.
2. **Original change query.** Supply the unprefixed filter to `query_vfs` with `ChangeView.FILES` and a callback to `Review.records` without `defer`. The selection compiler requests the fields used anywhere in the filter.
3. **Staged experiment.** Compile the same unprefixed filter using the existing outline split. Read predicate fields for each candidate and compute the output fields once on the first match. Reuse that record for repeated emissions. Compare ordered output values with the reference.

The full expression matters. `.changes[].path` parses as field access after iteration. `.changes[] | select(.path == "77.md") | .diff` starts with a pipeline. In `(.changes[] | .added) + .count`, the right operand still refers to the edit. Treating every expression containing `.changes[]` as a row filter changes its meaning.

The existing [attrs](#attrs-with-explicit-projection) and [Pydantic](#pydantic-with-selective-serialization) examples control when Python prepares a value. Neither a serializer nor a cached property alone decides which nested fields jq requests. The experiment preserved comparison behavior by passing ordinary dictionaries to purejq. It did not test a universal lazy-object adapter.
