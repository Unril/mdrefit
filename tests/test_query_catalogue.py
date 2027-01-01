"""Check the published jq catalogue against real queries and an unapplied move."""

import re
import shlex
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

from ruamel.yaml import YAML

from mdrefit.backend import Backend
from mdrefit.domain.paths import VfsPath
from mdrefit.domain.workspace import VfsEntryKind
from mdrefit.jq import selection
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.storage.filesystem import FileSystem, Snapshot
from tests.backend.support import move_file, prepare
from tests.cli.helpers import DiskCli

if TYPE_CHECKING:
    from scripts.generate_docs import Catalogue, RecordType


def _catalogue() -> Catalogue:
    path = Path(__file__).resolve().parents[1] / "dev-docs/jq.yaml"
    return YAML(typ="safe", pure=True).load(path)


def _field_types(record: RecordType) -> dict[str, str]:
    return {name: field["type"] for name, field in record["fields"].items()}


def test_catalogue_covers_public_jq_helpers() -> None:
    source = Path(selection.__file__).read_text(encoding="utf-8")
    signatures = re.findall(r"^def ([a-z]\w*(?:\([^)]*\))?):", source, re.MULTILINE)
    assert set(_catalogue()["functions"]) == set(signatures)


def test_tree_limits_depth_from_the_selected_directory_or_heading(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text(
        "# Start\n### A\n#### Child\n### B\n\nLast\npart\n----\n# End\n",
        encoding="utf-8",
    )
    (docs / "opaque.md").write_bytes(b"\xff")
    cli = DiskCli(tmp_path)
    assert cli.json("query", "-s", "tree(2)") == [
        ".",
        "└── docs",
        "    ├── guide.md",
        "    └── opaque.md",
    ]
    assert cli.json("query", "-s", "tree(1)") == [".", "└── docs"]
    assert cli.json("query", "docs/opaque.md", "-s", "tree(0)") == ["opaque.md"]
    assert cli.json("query", "docs/guide.md/# Start", "-s", "tree") == [
        "Start",
        "├── A",
        "│   └── Child",
        "├── B",
        "└── Last part",
    ]
    assert cli.json("query", "docs/guide.md/# Start", "-s", "tree(1)") == [
        "Start",
        "├── A",
        "├── B",
        "└── Last part",
    ]


def test_traverse_composes_with_standard_jq_walk(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text("# Start\n## Next\n", encoding="utf-8")
    selection = '[traverse | sections | .title] | walk(if type == "string" then ascii_upcase else . end)'
    assert DiskCli(tmp_path).json("query", "guide.md", "-s", selection) == [
        ["START", "NEXT"]
    ]


def test_catalogue_covers_each_node_kind() -> None:
    sample = _catalogue()["types"]["node"]
    workspace = FileSystem(
        Snapshot(
            {
                PurePosixPath("guide.md"): sample.get("sample", "").encode(),
                PurePosixPath("sub/data.txt"): b"data",
            }
        )
    ).workspace
    nodes = query_vfs(workspace, VfsQuery(select="traverse | [., keys, describe]"))
    fields: dict[str, set[str]] = {}
    for row, names, description in cast(
        tuple[tuple[dict[str, str], list[str], dict[str, object]], ...], nodes.items
    ):
        kind = row["kind"]
        fields.setdefault(kind, set()).update(names)
        assert set(row) == {"path", "kind"}
        assert description == {
            **row,
            "fields": {name: sample["fields"][name]["type"] for name in names},
        }

    assert set(fields) == set(VfsEntryKind)
    for kind, names in fields.items():
        assert names == {
            name
            for name, metadata in sample["fields"].items()
            if "kinds" not in metadata or kind in metadata["kinds"]
        }, kind


def test_common_queries_return_the_documented_stream(tmp_path: Path) -> None:
    catalogue = _catalogue()
    sample = catalogue["types"]["node"].get("sample", "")
    (tmp_path / "guide.md").write_bytes(sample.encode())
    cli = DiskCli(tmp_path)
    queries = catalogue["queries"]
    assert queries
    for question, query in queries.items():
        actual = cli.json("query", ".", "-s", query["select"])
        assert actual == query["expected"], question


def test_linked_paths_query_filters_and_deduplicates_before_export(
    tmp_path: Path,
) -> None:
    (tmp_path / "source.MD").write_text(
        "[Local](asset.markdown) [Again](./asset.markdown) "
        "[Missing](gone.txt) [External](https://example.com) ![Crop](image.png#crop)\n",
        encoding="utf-8",
    )
    (tmp_path / "asset.markdown").write_text("[Example](source.MD)\n", encoding="utf-8")
    (tmp_path / "image.png").write_bytes(b"")
    query = _catalogue()["queries"][
        "Which local targets exist even if a fragment is broken?"
    ]
    cli = DiskCli(tmp_path)
    assert cli.json("query", ".", "-s", query["select"]) == [
        "asset.markdown",
        "image.png",
    ]
    assert cli.json("query", ".", "-s", "traverse_fs | documents | .path") == [
        "source.MD"
    ]


def test_node_and_helper_examples() -> None:
    catalogue = _catalogue()
    types = catalogue["types"]
    guide = types["node"].get("sample", "").encode()
    workspace = FileSystem(Snapshot({PurePosixPath("guide.md"): guide})).workspace

    def check(root: str, examples: dict[str, object]) -> None:
        path = VfsPath() if root == "." else VfsPath.parse(root)
        for expression, expected in examples.items():
            page = query_vfs(workspace, VfsQuery(select=expression), root=path)
            assert page.items == (expected,), (root, expression)

    for name in ("node", "link", "audit"):
        for field in types[name]["fields"].values():
            check("guide.md", field["examples"])
    for helper in catalogue["functions"].values():
        check(helper.get("example_root", "guide.md"), helper["examples"])

    records = query_vfs(
        workspace,
        VfsQuery(select=".audit | [keys, describe], (.broken[0] | [keys, describe])"),
    )
    assert records.items == tuple(
        [sorted(types[name]["fields"]), _field_types(types[name])]
        for name in ("audit", "link")
    )


def test_describe_uses_shallow_value_types_for_jq_projections() -> None:
    fs = FileSystem(Snapshot({PurePosixPath("guide.md"): b"# Guide\n"}))
    result = query_vfs(
        fs.workspace,
        VfsQuery(
            select=(
                "{path: 1, kind: false, children: [], node: ., title: null, value: nan} | describe, "
                '([null, true, "text", 3, 1.25, infinite, -infinite, []] | map(describe)), (1 | type)'
            )
        ),
    )
    assert result.items == (
        {
            "path": "integer",
            "kind": "boolean",
            "children": "array",
            "node": "object",
            "title": "null",
            "value": "number",
        },
        [
            "null",
            "boolean",
            "string",
            "integer",
            "number",
            "number",
            "number",
            {"type": "array", "length": 0},
        ],
        "number",
    )


def test_closing_definitions_command_uses_the_reference_sample(tmp_path: Path) -> None:
    sample = _catalogue()["types"]["node"].get("sample", "")
    (tmp_path / "guide.md").write_bytes(sample.encode())
    page = (
        Path(__file__).resolve().parents[1]
        / "docs/src/content/docs/reference/query-fields.md"
    )
    (command,) = re.findall(
        r"`mdrefit (query [^`\n]+/@references -F raw)`",
        page.read_text(encoding="utf-8"),
    )
    assert DiskCli(tmp_path).text(*shlex.split(command)) == (
        "[first]: #faq\n[tips]: #tips\n[second]: #faq-1\n[home]: guide.md\n"
    )


def test_edit_examples_on_one_prepared_move(tmp_path: Path) -> None:
    types = _catalogue()["types"]
    guide = PurePosixPath("guide.md")
    (tmp_path / guide).write_bytes(types["node"].get("sample", "").encode())
    examples = [
        (expression, expected)
        for kind in ("edit", "stats", "change")
        for field in types[kind]["fields"].values()
        for expression, expected in field["examples"].items()
    ]
    selectors = ", ".join(f"({expr})" for expr, _ in examples)
    edit = prepare(
        Backend.for_workspace(tmp_path),
        move_file(guide, PurePosixPath("manual.md")),
        select=f"((., .stats, .changes[]) | [keys, describe]), {selectors}, ., .changes[]",
    )
    summary = {
        "edit_id": edit.edit_id,
        "status": "pending",
        "mode": "preview",
        "warnings": ["Unresolved reference [Help](missing.md#faq) in manual.md"],
    }
    change = {"path": "manual.md", "action": "move", "old_path": "guide.md"}
    assert edit.items[-2:] == (summary, change)
    assert edit.items[:3] == (
        [
            sorted(types["edit"]["fields"]),
            {**summary, "fields": _field_types(types["edit"])},
        ],
        [sorted(types["stats"]["fields"]), _field_types(types["stats"])],
        [
            sorted(types["change"]["fields"]),
            {**change, "fields": _field_types(types["change"])},
        ],
    )
    for (expr, expected), actual in zip(examples, edit.items[3:-2], strict=True):
        assert actual == expected, expr
