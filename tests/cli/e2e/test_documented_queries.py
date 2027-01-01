"""Check the published jq catalogue against real queries and an unapplied move."""

import re
import shlex
from pathlib import Path

import pytest

from mdrefit.domain.workspace import VfsEntryKind
from scripts.docs.jq import RecordType, catalogue
from scripts.docs.markdown import SITE_DOCS
from tests.cli.e2e.replay import normalize
from tests.cli.helpers import DiskCli


def _workspace(path: Path, sample: str) -> DiskCli:
    (path / sample).write_bytes(catalogue()["samples"][sample]["content"].encode())
    return DiskCli(path)


def _field_types(record: RecordType) -> dict[str, str]:
    return {name: field["type"] for name, field in record["fields"].items()}


def test_catalogue_covers_each_node_kind(tmp_path: Path) -> None:
    data = catalogue()
    sample = data["types"]["node"]
    cli = _workspace(tmp_path, data["defaults"]["sample"])
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/data.txt").write_bytes(b"data")
    nodes = cli.json("query", ".", "-s", "traverse | [., keys, describe]")
    fields: dict[str, set[str]] = {}
    for row, names, description in nodes:
        kind = row["kind"]
        fields.setdefault(kind, set()).update(names)
        assert set(row) == set(sample.get("summary", [])) == {"path", "kind"}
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
    query = catalogue()["queries"]["local-targets"]
    cli = DiskCli(tmp_path)
    assert cli.json("query", ".", "-s", query["select"]) == [
        "asset.markdown",
        "image.png",
    ]
    assert cli.json("query", ".", "-s", "traverse_fs | documents | .path") == [
        "source.MD"
    ]


def test_catalogue_examples_match_terminal_output(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    data = catalogue()
    defaults = data["defaults"]
    workspaces: dict[str, DiskCli] = {}
    for name in data["samples"]:
        root = tmp_path / name
        root.mkdir()
        workspaces[name] = _workspace(root, name)
    guide = workspaces[defaults["sample"]]
    edit_id = guide.json(*shlex.split(defaults["prepare"]))["edit_id"]

    def check(cli: DiskCli, root: str, examples: dict[str, str]) -> None:
        root = root.replace(defaults["edit_root"], edit_id)
        assert examples, root
        for expression, expected in examples.items():
            with subtests.test(root=root, selector=expression):
                code, output, err = cli.run(
                    "--color", "never", "query", root, "-s", expression, is_tty=True
                )
                assert code.value == 0, err
                assert normalize(output, None) == expected

    assert data["queries"]
    for query in data["queries"].values():
        root = query.get("root", defaults["query_root"])
        check(guide, root, {query["select"]: query["expected"]})
    for record in data["types"].values():
        sample_name = record.get("sample", defaults["sample"])
        root = record.get("root", defaults["root"])
        for field in record["fields"].values():
            cli = workspaces[field.get("sample", sample_name)]
            check(cli, field.get("root", root), field["examples"])
    for helper in data["functions"].values():
        check(guide, helper.get("root", defaults["root"]), helper["examples"])


def test_tree_emits_separate_strings_even_when_the_terminal_shows_an_outline(
    tmp_path: Path,
) -> None:
    data = catalogue()
    cli = _workspace(tmp_path, data["defaults"]["sample"])
    outline = data["functions"]["tree"]["examples"]["tree"]
    assert cli.json("query", ".", "-s", "tree") == outline.splitlines()
    assert cli.json("query", ".", "-s", "[tree]") == [outline.splitlines()]


def test_audit_and_link_records_describe_the_catalogue_fields(tmp_path: Path) -> None:
    types = catalogue()["types"]
    defaults = catalogue()["defaults"]
    cli = _workspace(tmp_path, defaults["sample"])

    audit = types["audit"]["selector"]
    link = types["link"]["selector"]
    records = cli.json(
        "query", defaults["root"], "-s", f"({audit}, first({link})) | [keys, describe]"
    )
    assert records == [
        [sorted(types[name]["fields"]), _field_types(types[name])]
        for name in ("audit", "link")
    ]


def test_code_block_reference_distinguishes_direct_and_nested_blocks(
    tmp_path: Path,
) -> None:
    defaults = catalogue()["defaults"]
    record = catalogue()["types"]["code_block"]
    cli = _workspace(tmp_path, record.get("sample", defaults["sample"]))
    root = record.get("root", defaults["root"])
    blocks = cli.json("query", root, "-s", record["selector"])
    assert len(blocks) == 2
    assert blocks[1]["path"].startswith(f"{blocks[0]['path']}/")
    assert cli.json("query", root, "-s", ".code_blocks[]") == blocks[:1]
    assert set(blocks[0]) == set(record.get("summary", []))


def test_closing_definitions_command_uses_the_reference_sample(tmp_path: Path) -> None:
    cli = _workspace(tmp_path, catalogue()["defaults"]["sample"])
    page = SITE_DOCS / "reference/query-fields.md"
    (command,) = re.findall(
        r"`mdrefit (query [^`\n]+/@references -F raw)`",
        page.read_text(encoding="utf-8"),
    )
    assert cli.text(*shlex.split(command)) == (
        "[first]: #faq\n[tips]: #tips\n[second]: #faq-1\n[home]: guide.md\n"
    )


def test_edit_reference_matches_the_prepared_move_summary_and_types(
    tmp_path: Path,
) -> None:
    data = catalogue()
    types = data["types"]
    cli = _workspace(tmp_path, data["defaults"]["sample"])
    edit_id = cli.json(*shlex.split(data["defaults"]["prepare"]))["edit_id"]
    root = data["defaults"]["edit_root"]
    assert {types[kind].get("root") for kind in ("edit", "stats", "change")} == {root}
    stats = types["stats"]["selector"]
    changes = types["change"]["selector"]
    items = cli.json(
        "query",
        edit_id,
        "-s",
        f"((., {stats}, {changes}) | [keys, describe]), ., {changes}",
    )
    assert items["edit_id"] == edit_id
    edit, stats_info, change_info, summary, change = items["items"]
    assert summary["edit_id"] == edit_id
    assert set(summary) == set(types["edit"].get("summary", []))
    assert set(change) == set(types["change"].get("summary", [])) | set(
        types["change"].get("optional_summary", {})
    )
    assert edit == [
        sorted(types["edit"]["fields"]),
        {**summary, "fields": _field_types(types["edit"])},
    ]
    assert stats_info == [
        sorted(types["stats"]["fields"]),
        _field_types(types["stats"]),
    ]
    assert change_info == [
        sorted(types["change"]["fields"]),
        {**change, "fields": _field_types(types["change"])},
    ]
