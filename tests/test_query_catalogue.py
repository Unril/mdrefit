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
    from scripts.generate_docs import Catalogue


def _catalogue() -> Catalogue:
    path = Path(__file__).resolve().parents[1] / "dev-docs/jq.yaml"
    return YAML(typ="safe", pure=True).load(path)


def test_catalogue_covers_public_jq_helpers() -> None:
    source = Path(selection.__file__).read_text(encoding="utf-8")
    signatures = re.findall(r"^def ([a-z]\w*(?:\([^)]*\))?):", source, re.MULTILINE)
    assert set(_catalogue()["functions"]) == set(signatures)


def test_tree_stops_at_files_and_restarts_at_the_selected_heading(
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
    assert cli.json("query", "-s", "tree") == [
        ".",
        "└── docs",
        "    ├── guide.md",
        "    └── opaque.md",
    ]
    assert cli.json("query", "docs/guide.md/# Start", "-s", "tree") == [
        "Start",
        "├── A",
        "│   └── Child",
        "├── B",
        "└── Last part",
    ]


def test_walk_preserves_standard_jq_walk_with_an_argument(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text("# Start\n## Next\n", encoding="utf-8")
    selection = '[walk | sections | .title] | walk(if type == "string" then ascii_upcase else . end)'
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
    nodes = query_vfs(workspace, VfsQuery(select="walk | [.kind, keys]"))
    fields: dict[str, set[str]] = {}
    for kind, names in cast(tuple[tuple[str, list[str]], ...], nodes.items):
        fields.setdefault(kind, set()).update(names)

    assert set(fields) == set(VfsEntryKind)
    for kind, names in fields.items():
        assert names == {
            name
            for name, metadata in sample["fields"].items()
            if "kinds" not in metadata or kind in metadata["kinds"]
        }, kind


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
        workspace, VfsQuery(select=".audit | keys, (.broken[0] | keys)")
    )
    assert records.items == (
        sorted(types["audit"]["fields"]),
        sorted(types["link"]["fields"]),
    )


def test_closing_definitions_command_uses_the_reference_sample(tmp_path: Path) -> None:
    sample = _catalogue()["types"]["node"].get("sample", "")
    (tmp_path / "guide.md").write_bytes(sample.encode())
    page = (
        Path(__file__).resolve().parents[1]
        / "docs/src/content/docs/reference/query-fields.md"
    )
    (command,) = re.findall(
        r"`mdrefit (query [^`\n]+/@references)`", page.read_text(encoding="utf-8")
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
        select=f"keys, (.stats | keys), (.changes[] | keys), {selectors}",
    )
    assert edit.items[:3] == tuple(
        sorted(types[kind]["fields"]) for kind in ("edit", "stats", "change")
    )
    for (expr, expected), actual in zip(examples, edit.items[3:], strict=True):
        assert actual == expected, expr
